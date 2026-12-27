"use client";

import React, { useState, useEffect, useCallback, useRef, useMemo } from "react";
import {
  Film,
  Plus,
  Trash2,
  Loader2,
  Sparkles,
  ExternalLink,
  AlertTriangle,
  Edit3,
  Check,
  X,
  Clock,
  Camera,
  Aperture,
  Frame,
  Sun,
  Drama,
  Gauge,
  MessageSquareText,
  SlidersHorizontal,
  Layers,
} from "lucide-react";
import { Shot, api, getErrorMessage, sanitizeSceneKeyframeUrl } from "@/lib/api";
import {
  DEFAULT_CAMERAS,
  DEFAULT_LENSES,
  DEFAULT_COMPOSITIONS,
  DEFAULT_LIGHTING,
  DEFAULT_ACTING,
  DEFAULT_SPEEDS,
} from "@/lib/studio-constants";
import ObsidianDropdown from "@/components/ui/ObsidianDropdown";
import { cn } from "@/lib/utils";

export type BatchShotRenderStatus = "queued" | "processing" | "completed" | "failed";

interface ShotListManagerProps {
  sceneId: string;
  initialShots?: Shot[];
  refreshKey?: number;
  selectedProvider?: string;
  selectedModel?: string;
  isBatchGenerating?: boolean;
  batchShotStatuses?: Record<string, BatchShotRenderStatus>;
  batchShotErrors?: Record<string, string>;
  onShotsUpdated?: () => void;
  onPrimaryShotUpdated?: (previewUrl: string, provider: string) => void;
}

interface OpticalSpecItem {
  label: string;
  code: string;
  primary: string;
  detail: string;
  icon: React.ReactNode;
}

const CAMERA_MAP = new Map(DEFAULT_CAMERAS.map((c) => [c.code, c]));
const LENS_MAP = new Map(DEFAULT_LENSES.map((l) => [l.code, l]));
const COMP_MAP = new Map(DEFAULT_COMPOSITIONS.map((c) => [c.code, c]));
const LIGHT_MAP = new Map(DEFAULT_LIGHTING.map((l) => [l.code, l]));
const ACTING_MAP = new Map(DEFAULT_ACTING.map((a) => [a.code, a]));
const SPEED_MAP = new Map(DEFAULT_SPEEDS.map((s) => [s.code, s]));

// --- Phase 3 time-segment drafts (auto-chained, last segment absorbs drift) ---

export interface ShotSegmentDraft {
  action: string;
  duration: number;
  camera_motion: string;
  speed_code: string;
  dialogue: string;
  camera_code: string;
  lens_code: string;
  transition_type: string;
  // Schema v2 lanes preserved round-trip when editing legacy shots;
  // the mini editor does not add inputs for them yet.
  atmosphere?: string;
  framing?: string;
  sfx?: string;
  ambience?: string;
  foley?: string;
  continuity_delta?: string;
  dialogue_start_sec?: number | null;
  dialogue_end_sec?: number | null;
}

function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

export function formatShotSegmentRange(start: number, end: number): string {
  const fmt = (sec: number) => {
    const totalTenths = Math.round((Number(sec) || 0) * 10);
    const mm = Math.floor(totalTenths / 600).toString().padStart(2, "0");
    const ss = Math.floor((totalTenths % 600) / 10).toString().padStart(2, "0");
    const tenth = Math.abs(totalTenths % 10);
    return `${mm}:${ss}.${tenth}`;
  };
  return `[${fmt(start)}-${fmt(end)}]`;
}

export function shotIsOner(shot: Shot): boolean {
  if (shot.is_oner) return true;
  const layers = shot.fg_bg_layers || {};
  if (layers.is_oner === true) return true;
  return String(layers.coverage_style || "").trim().toLowerCase() === "visceral_oner";
}

export function storedShotSegments(shot: Shot): Array<Record<string, any>> {
  if (Array.isArray(shot.time_segments) && shot.time_segments.length > 0) {
    return shot.time_segments as Array<Record<string, any>>;
  }
  const fromLayers = shot.fg_bg_layers?.time_segments;
  return Array.isArray(fromLayers) ? (fromLayers as Array<Record<string, any>>) : [];
}

export function draftSegmentsFromShot(shot: Shot, fallbackAction: string): ShotSegmentDraft[] {
  const total = Number(shot.duration_seconds) || 5.0;
  const stored = storedShotSegments(shot);
  if (stored.length === 0) {
    return [
      {
        action: fallbackAction,
        duration: total,
        camera_motion: "",
        speed_code: shot.speed_code || "#Speed 01",
        dialogue: shot.dialogue || "",
        camera_code: shot.camera_code || "#Cam 01",
        lens_code: shot.lens_code || "#Lens 01",
        transition_type: shot.transition_type || "NONE",
      },
    ];
  }
  return stored.map((seg, idx) => ({
    action: String(seg.action || ""),
    duration: round2(
      Number(seg.end_sec ?? total) - Number(seg.start_sec ?? 0) || (idx === stored.length - 1 ? total : 1)
    ),
    camera_motion: String(seg.camera_motion || ""),
    speed_code: String(seg.speed_code || shot.speed_code || "#Speed 01"),
    dialogue: String(seg.dialogue || ""),
    camera_code: String(seg.camera_code || shot.camera_code || "#Cam 01"),
    lens_code: String(seg.lens_code || shot.lens_code || "#Lens 01"),
    transition_type: String(seg.transition_type || "NONE"),
    atmosphere: String(seg.atmosphere || ""),
    framing: String(seg.framing || ""),
    sfx: String(seg.sfx || ""),
    ambience: String(seg.ambience || ""),
    foley: String(seg.foley || ""),
    continuity_delta: String(seg.continuity_delta || ""),
    dialogue_start_sec:
      seg.dialogue_start_sec != null ? Number(seg.dialogue_start_sec) : null,
    dialogue_end_sec: seg.dialogue_end_sec != null ? Number(seg.dialogue_end_sec) : null,
  }));
}

export interface ChainedSegments {
  segments: Array<Record<string, any>>;
  ranges: Array<{ start: number; end: number }>;
  error: string | null;
}

export function chainSegmentDrafts(
  drafts: ShotSegmentDraft[],
  totalDuration: number,
  isOner: boolean
): ChainedSegments {
  const total = round2(Math.min(10, Math.max(1, totalDuration || 5.0)));
  if (!drafts || drafts.length === 0) {
    return { segments: [], ranges: [], error: "Add at least one time segment." };
  }
  let cursor = 0;
  const ranges: Array<{ start: number; end: number }> = [];
  for (let i = 0; i < drafts.length - 1; i += 1) {
    const dur = Number(drafts[i].duration);
    if (!Number.isFinite(dur) || dur < 1.0) {
      return { segments: [], ranges: [], error: `Segment ${i + 1} must be at least 1.0s.` };
    }
    ranges.push({ start: round2(cursor), end: round2(cursor + dur) });
    cursor = round2(cursor + dur);
  }
  const lastDuration = round2(total - cursor);
  if (lastDuration < 1.0) {
    return {
      segments: [],
      ranges: [],
      error: `Last segment would be ${lastDuration.toFixed(1)}s; shorten earlier segments so the last segment keeps at least 1.0s.`,
    };
  }
  ranges.push({ start: round2(cursor), end: total });

  const segments = drafts.map((draft, i) => {
    const seg: Record<string, any> = {
      start_sec: ranges[i].start,
      end_sec: ranges[i].end,
      action: draft.action.trim(),
      camera_motion: draft.camera_motion.trim() || null,
      speed_code: draft.speed_code || null,
      dialogue: draft.dialogue.trim() || null,
      transition_type: draft.transition_type || "NONE",
    };
    if (isOner) {
      seg.camera_code = draft.camera_code || null;
      seg.lens_code = draft.lens_code || null;
    }
    if (draft.atmosphere?.trim()) seg.atmosphere = draft.atmosphere.trim();
    if (draft.framing?.trim()) seg.framing = draft.framing.trim();
    if (draft.sfx?.trim()) seg.sfx = draft.sfx.trim();
    if (draft.ambience?.trim()) seg.ambience = draft.ambience.trim();
    if (draft.foley?.trim()) seg.foley = draft.foley.trim();
    if (draft.continuity_delta?.trim()) seg.continuity_delta = draft.continuity_delta.trim();
    if (draft.dialogue_start_sec != null) seg.dialogue_start_sec = draft.dialogue_start_sec;
    if (draft.dialogue_end_sec != null) seg.dialogue_end_sec = draft.dialogue_end_sec;
    return seg;
  });
  return { segments, ranges, error: null };
}

function getShotStatusBadgeClass(status?: string): string {
  const norm = (status || "PLANNED").trim().toUpperCase();
  if (norm === "APPROVED" || norm === "COMPLETED") {
    return "bg-emerald-500/15 text-emerald-300 border-emerald-500/35";
  }
  if (norm === "GENERATING") {
    return "bg-amber-500/15 text-amber-300 border-amber-500/35";
  }
  if (norm === "COMPILED") {
    return "bg-blue-500/15 text-blue-300 border-blue-500/35";
  }
  return "bg-panel text-obsidian-secondary border-border";
}

function OpticalSpecCell({ label, code, primary, detail, icon }: OpticalSpecItem) {
  return (
    <div
      className="min-w-0 h-full px-3 py-2.5 rounded-lg bg-panel/80 border border-border/80 flex flex-col justify-between gap-1"
      title={`${label}: ${code} — ${primary}${detail ? ` (${detail})` : ""}`}
    >
      <div className="flex items-center justify-between gap-2 min-w-0">
        <div className="flex items-center gap-1.5 min-w-0 text-[9px] uppercase tracking-wider text-obsidian-muted font-semibold leading-none">
          <span className="text-amber-500/85 shrink-0">{icon}</span>
          <span className="truncate">{label}</span>
        </div>
        <span className="px-1.5 py-0.5 rounded bg-canvas border border-border/80 text-[10px] font-mono font-bold text-amber-400 shrink-0 leading-none">
          {code}
        </span>
      </div>
      <div className="text-[11px] font-semibold text-obsidian-primary truncate leading-snug font-sans">
        {primary}
      </div>
      <div className="text-[10px] text-obsidian-secondary truncate leading-tight font-sans">
        {detail || "Standard preset"}
      </div>
    </div>
  );
}

export default function ShotListManager({
  sceneId,
  initialShots,
  refreshKey = 0,
  selectedProvider = "google_flow",
  selectedModel = "muse-image-1.0",
  isBatchGenerating = false,
  batchShotStatuses,
  batchShotErrors,
  onShotsUpdated,
  onPrimaryShotUpdated,
}: ShotListManagerProps) {
  const [shots, setShots] = useState<Shot[]>(initialShots || []);
  const [isLoadingShots, setIsLoadingShots] = useState<boolean>(!(initialShots && initialShots.length > 0));
  const [isAddingShot, setIsAddingShot] = useState(false);
  const [sectionError, setSectionError] = useState<string | null>(null);
  const [expandedNotesShots, setExpandedNotesShots] = useState<Record<string, boolean>>({});
  const [failedThumbUrls, setFailedThumbUrls] = useState<Record<string, boolean>>({});

  // New shot form
  const [newCamCode, setNewCamCode] = useState("#Cam 01");
  const [newLensCode, setNewLensCode] = useState("#Lens 01");
  const [newCompCode, setNewCompCode] = useState("#Comp 01");
  const [newLightCode, setNewLightCode] = useState("#Light 01");
  const [newActCode, setNewActCode] = useState("#Act 01");
  const [newSpeedCode, setNewSpeedCode] = useState("#Speed 01");
  const [newTransitionType, setNewTransitionType] = useState("NONE");
  const [newDialogue, setNewDialogue] = useState("");
  const [newDuration, setNewDuration] = useState(5.0);
  const [newPromptOverride, setNewPromptOverride] = useState("");

  // Inline shot editing state
  const [editingShotId, setEditingShotId] = useState<string | null>(null);
  const [editForm, setEditForm] = useState<{
    camera_code: string;
    lens_code: string;
    comp_code: string;
    light_code: string;
    act_code: string;
    speed_code: string;
    duration_seconds: string;
    transition_type: string;
    dialogue: string;
    prompt_override: string;
    is_oner: boolean;
    segments: ShotSegmentDraft[];
  } | null>(null);
  const [isSavingEdit, setIsSavingEdit] = useState(false);

  // Inline custom background override editor (avoids browser window.prompt blockers)
  const [editingBgShotId, setEditingBgShotId] = useState<string | null>(null);
  const [customBgInput, setCustomBgInput] = useState("");
  const [savingBgShotId, setSavingBgShotId] = useState<string | null>(null);

  const [isSubmitting, setIsSubmitting] = useState(false);
  const [generatingShotId, setGeneratingShotId] = useState<string | null>(null);
  const [deletingShotId, setDeletingShotId] = useState<string | null>(null);
  const [resettingBgShotId, setResettingBgShotId] = useState<string | null>(null);
  const [shotErrors, setShotErrors] = useState<Record<string, string>>({});
  const shotPollCancelledRef = useRef(false);

  useEffect(() => {
    shotPollCancelledRef.current = false;
    setIsLoadingShots(true);
    setEditingShotId(null);
    setEditForm(null);
    setEditingBgShotId(null);
    setSectionError(null);
    setExpandedNotesShots({});
    return () => {
      shotPollCancelledRef.current = true;
    };
  }, [sceneId]);

  const loadShots = useCallback(async (): Promise<Shot[]> => {
    try {
      const res = await api.scenes.listShots(sceneId);
      const list = res?.data || [];
      setShots(list);
      return list;
    } catch {
      // Keep current shots state on transient fetch error
      return [];
    } finally {
      setIsLoadingShots(false);
    }
  }, [sceneId]);

  useEffect(() => {
    if (sceneId) {
      loadShots();
    }
  }, [sceneId, refreshKey, loadShots]);

  const totalOpticalDuration = useMemo(
    () => shots.reduce((sum, sh) => sum + (Number(sh.duration_seconds) || 0), 0),
    [shots]
  );

  const nextShotNumber = useMemo(
    () => Math.max(0, ...shots.map((s) => s.shot_number || 0)) + 1,
    [shots]
  );

  const handleCreateShot = async () => {
    try {
      setIsSubmitting(true);
      setSectionError(null);
      await api.scenes.createShot(sceneId, {
        shot_number: nextShotNumber,
        camera_code: newCamCode,
        lens_code: newLensCode,
        comp_code: newCompCode,
        light_code: newLightCode,
        act_code: newActCode,
        speed_code: newSpeedCode,
        transition_type: newTransitionType,
        dialogue: newDialogue.trim() || undefined,
        duration_seconds: newDuration,
        prompt_override: newPromptOverride.trim() || undefined,
      });

      setIsAddingShot(false);
      setNewPromptOverride("");
      setNewDialogue("");
      await loadShots();
      onShotsUpdated?.();
    } catch (err) {
      setSectionError(getErrorMessage(err, "Failed to add shot."));
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleStartEditShot = (shot: Shot) => {
    setEditingShotId(shot.id);
    setShotErrors((prev) => ({ ...prev, [shot.id]: "" }));
    const promptOverride =
      shot.prompt_override || (shot.fg_bg_layers?.prompt_override as string) || "";
    setEditForm({
      camera_code: shot.camera_code || "#Cam 01",
      lens_code: shot.lens_code || "#Lens 01",
      comp_code: shot.comp_code || shot.composition_code || "#Comp 01",
      light_code: shot.light_code || shot.lighting_code || "#Light 01",
      act_code: shot.act_code || shot.action_code || "#Act 01",
      speed_code: shot.speed_code || "#Speed 01",
      duration_seconds: String(shot.duration_seconds || 5.0),
      transition_type: shot.transition_type || "NONE",
      dialogue: shot.dialogue || "",
      prompt_override: promptOverride,
      is_oner: shotIsOner(shot),
      segments: draftSegmentsFromShot(shot, promptOverride || shot.dialogue || ""),
    });
  };

  const updateSegmentDraft = (index: number, patch: Partial<ShotSegmentDraft>) => {
    setEditForm((prev) => {
      if (!prev) return prev;
      const segments = prev.segments.map((seg, i) => (i === index ? { ...seg, ...patch } : seg));
      return { ...prev, segments };
    });
    // A stale save-error banner must not contradict the now-valid editor
    // state; the inline chain error remains visible while input is invalid.
    if (editingShotId) {
      setShotErrors((prev) => (prev[editingShotId] ? { ...prev, [editingShotId]: "" } : prev));
    }
  };

  const handleAddSegment = () => {
    if (!editForm || !editingShotId) return;
    const parsed = parseFloat(editForm.duration_seconds);
    const total = Number.isFinite(parsed) ? Math.min(10, Math.max(1, parsed)) : 5.0;
    const chained = chainSegmentDrafts(editForm.segments, total, editForm.is_oner);
    if (chained.error || chained.ranges.length === 0) {
      setShotErrors((prev) => ({ ...prev, [editingShotId]: chained.error || "Cannot add segment." }));
      return;
    }
    const lastRange = chained.ranges[chained.ranges.length - 1];
    const lastDuration = round2(lastRange.end - lastRange.start);
    if (lastDuration < 2.0) {
      setShotErrors((prev) => ({
        ...prev,
        [editingShotId]: "Last segment is too short to split (needs at least 2.0s).",
      }));
      return;
    }
    const half = round2(lastDuration / 2);
    setEditForm((prev) => {
      if (!prev) return prev;
      const segments = prev.segments.map((seg, i) =>
        i === prev.segments.length - 1 ? { ...seg, duration: half } : seg
      );
      const source = segments[segments.length - 1];
      segments.push({ ...source, action: "", duration: round2(lastDuration - half) });
      return { ...prev, segments };
    });
    setShotErrors((prev) => ({ ...prev, [editingShotId]: "" }));
  };

  const handleRemoveSegment = (index: number) => {
    if (editingShotId) {
      setShotErrors((prev) => (prev[editingShotId] ? { ...prev, [editingShotId]: "" } : prev));
    }
    setEditForm((prev) => {
      if (!prev || prev.segments.length <= 1) return prev;
      const removedDuration = prev.segments[index].duration;
      const segments = prev.segments
        .filter((_, i) => i !== index)
        .map((seg, i) => {
          // Deposit the removed beat into the previous segment (or the next
          // one when removing the first) so the chain keeps covering the shot.
          const target = index === 0 ? 0 : index - 1;
          return i === target ? { ...seg, duration: round2(seg.duration + removedDuration) } : seg;
        });
      return { ...prev, segments };
    });
  };

  const handleSaveEditShot = async (shotId: string) => {
    if (!editForm) return;
    const parsedDuration = parseFloat(editForm.duration_seconds);
    const clampedDuration = Number.isFinite(parsedDuration)
      ? Math.min(10, Math.max(1, parsedDuration))
      : 5.0;
    const chained = chainSegmentDrafts(editForm.segments, clampedDuration, editForm.is_oner);
    if (chained.error) {
      setShotErrors((prev) => ({ ...prev, [shotId]: chained.error as string }));
      return;
    }
    try {
      setIsSavingEdit(true);
      setShotErrors((prev) => ({ ...prev, [shotId]: "" }));
      await api.scenes.updateShot(shotId, {
        camera_code: editForm.camera_code,
        lens_code: editForm.lens_code,
        comp_code: editForm.comp_code,
        light_code: editForm.light_code,
        act_code: editForm.act_code,
        speed_code: editForm.speed_code,
        duration_seconds: clampedDuration,
        transition_type: editForm.transition_type,
        dialogue: editForm.dialogue,
        prompt_override: editForm.prompt_override,
        time_segments: chained.segments,
        is_oner: editForm.is_oner,
      });
      setEditingShotId(null);
      setEditForm(null);
      await loadShots();
      onShotsUpdated?.();
    } catch (err) {
      setShotErrors((prev) => ({
        ...prev,
        [shotId]: getErrorMessage(err, "Failed to update shot"),
      }));
    } finally {
      setIsSavingEdit(false);
    }
  };

  const handleDeleteShot = async (shotId: string) => {
    try {
      setDeletingShotId(shotId);
      setShotErrors((prev) => ({ ...prev, [shotId]: "" }));
      await api.scenes.deleteShot(shotId);
      await loadShots();
      onShotsUpdated?.();
    } catch (err) {
      setShotErrors((prev) => ({
        ...prev,
        [shotId]: getErrorMessage(err, "Failed to delete shot"),
      }));
    } finally {
      setDeletingShotId(null);
    }
  };

  const handleGenerateShotPreview = async (shotId: string) => {
    try {
      setGeneratingShotId(shotId);
      setShotErrors((prev) => ({ ...prev, [shotId]: "" }));
      const res = await api.scenes.generateShotPreview(shotId, {
        aspect_ratio: "16:9",
        provider: selectedProvider,
        model: selectedProvider === "muse_image" ? selectedModel : undefined,
        respect_provider_override: true,
        enable_fallback: false,
      });

      const queuedJobId =
        res?.status === "queued" || res?.data?.status === "queued"
          ? res?.job_id || res?.data?.job_id
          : undefined;

      if (queuedJobId) {
        const startMs = Date.now();
        let consecutiveErrors = 0;
        while (!shotPollCancelledRef.current) {
          if (Date.now() - startMs >= 450_000) {
            api.flow.cancelJob(queuedJobId).catch(() => undefined);
            const timeoutErr = new Error("Timeout menunggu antrean Google Flow untuk shot ini (450 detik).");
            (timeoutErr as any).isTerminalFlowError = true;
            throw timeoutErr;
          }
          await new Promise((resolve) => setTimeout(resolve, 3000));
          if (shotPollCancelledRef.current) return;

          try {
            const job = await api.flow.getJob(queuedJobId);
            consecutiveErrors = 0;
            if (job.status === "completed" && job.image_url) {
              const freshShots = await loadShots();
              onShotsUpdated?.();
              if ((freshShots[0]?.id || shots[0]?.id) === shotId) {
                onPrimaryShotUpdated?.(job.image_url, "google_flow");
              }
              return;
            }
            if (job.status === "completed") {
              const missingErr = new Error("Google Flow selesai tanpa file gambar yang valid.");
              (missingErr as any).isTerminalFlowError = true;
              throw missingErr;
            }
            if (job.status === "failed" || job.status === "cancelled") {
              const termErr = new Error(
                job.error_message ||
                  (job.status === "cancelled"
                    ? "Job Google Flow dibatalkan."
                    : "Generasi Google Flow shot gagal.")
              );
              (termErr as any).isTerminalFlowError = true;
              throw termErr;
            }
          } catch (pollErr: any) {
            if (pollErr?.isTerminalFlowError) {
              throw pollErr;
            }
            consecutiveErrors++;
            if (consecutiveErrors >= 5) {
              throw new Error(
                pollErr?.message || "Koneksi terputus saat memeriksa status render Google Flow."
              );
            }
          }
        }
        return;
      }

      const freshShots = await loadShots();
      onShotsUpdated?.();
      if ((freshShots[0]?.id || shots[0]?.id) === shotId && res?.data?.preview_url) {
        onPrimaryShotUpdated?.(
          res.data.preview_url,
          res.data.provider || selectedProvider
        );
      }
    } catch (err) {
      console.error(err);
      setShotErrors((prev) => ({
        ...prev,
        [shotId]: getErrorMessage(err, "Failed to generate visual preview for shot"),
      }));
    } finally {
      setGeneratingShotId(null);
    }
  };

  const handleResetBackground = async (shotId: string) => {
    try {
      setResettingBgShotId(shotId);
      setShotErrors((prev) => ({ ...prev, [shotId]: "" }));
      await api.scenes.resetShotBackground(shotId);
      await loadShots();
      onShotsUpdated?.();
    } catch (err) {
      setShotErrors((prev) => ({
        ...prev,
        [shotId]: getErrorMessage(err, "Failed to reset background override"),
      }));
    } finally {
      setResettingBgShotId(null);
    }
  };

  const handleSetCustomBackground = async (shotId: string, customBg: string) => {
    const trimmed = customBg.trim();
    if (!trimmed) return;
    try {
      setSavingBgShotId(shotId);
      setShotErrors((prev) => ({ ...prev, [shotId]: "" }));
      await api.scenes.setShotCustomBackground(shotId, trimmed);
      setEditingBgShotId(null);
      setCustomBgInput("");
      await loadShots();
      onShotsUpdated?.();
    } catch (err) {
      setShotErrors((prev) => ({
        ...prev,
        [shotId]: getErrorMessage(err, "Failed to set custom background"),
      }));
    } finally {
      setSavingBgShotId(null);
    }
  };

  return (
    <div className="p-4 rounded-xl bg-panel border border-border space-y-4 font-sans text-xs">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <Film className="w-4 h-4 text-amber-500 shrink-0" />
          <h4 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary">
            Shot List &amp; Optical Setup
          </h4>
          <span className="px-2 py-0.5 rounded-md bg-canvas border border-border font-mono text-[10px] font-semibold text-obsidian-secondary">
            {shots.length} {shots.length === 1 ? "Shot" : "Shots"}
          </span>
          {shots.length > 0 && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-canvas border border-border font-mono text-[10px] text-obsidian-muted">
              <Clock className="w-3 h-3 text-amber-500/80" />
              <span>{totalOpticalDuration.toFixed(1)}s total</span>
            </span>
          )}
        </div>

        <button
          type="button"
          onClick={() => {
            setSectionError(null);
            setIsAddingShot(!isAddingShot);
          }}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-amber-400 font-mono text-[11px] font-bold transition-all shrink-0"
        >
          {isAddingShot ? <X className="w-3.5 h-3.5" /> : <Plus className="w-3.5 h-3.5" />}
          <span>{isAddingShot ? "Close Form" : "Add Shot"}</span>
        </button>
      </div>

      {sectionError && (
        <div className="p-2.5 rounded-lg bg-rose-500/10 border border-rose-500/30 text-rose-300 font-mono text-[11px] flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            <span className="break-words">{sectionError}</span>
          </div>
          <button
            type="button"
            onClick={() => setSectionError(null)}
            className="text-rose-400 hover:text-rose-200 p-0.5 shrink-0"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Add Shot Inline Form */}
      {isAddingShot && (
        <div className="p-3.5 rounded-xl bg-canvas border border-amber-500/40 space-y-3 font-mono text-xs animate-in fade-in duration-150">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] text-amber-500 font-bold uppercase tracking-wider">
              Configure Shot #{nextShotNumber}
            </span>
            <span className="text-[10px] text-obsidian-muted">Optical &amp; Staging Matrix</span>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <ObsidianDropdown
              size="sm"
              label="Camera Movement"
              options={DEFAULT_CAMERAS.map((c) => ({
                value: c.code,
                title: `${c.code}: ${c.name}`,
                description: c.description || c.movement,
                badge: c.movement,
              }))}
              value={newCamCode}
              onChange={(val) => setNewCamCode(val)}
            />

            <ObsidianDropdown
              size="sm"
              label="Lens Prime"
              options={DEFAULT_LENSES.map((l) => ({
                value: l.code,
                title: `${l.code}: ${l.name}`,
                description: l.visual_field || l.focal,
                badge: l.focal,
              }))}
              value={newLensCode}
              onChange={(val) => setNewLensCode(val)}
            />

            <ObsidianDropdown
              size="sm"
              label="Composition"
              options={DEFAULT_COMPOSITIONS.map((cp) => ({
                value: cp.code,
                title: `${cp.code}: ${cp.name}`,
                description: cp.description || cp.framing,
                badge: "Framing",
              }))}
              value={newCompCode}
              onChange={(val) => setNewCompCode(val)}
            />

            <ObsidianDropdown
              size="sm"
              label="Lighting"
              options={DEFAULT_LIGHTING.map((lg) => ({
                value: lg.code,
                title: `${lg.code}: ${lg.name}`,
                description: lg.mood || lg.mood_application,
                badge: "Illumination",
              }))}
              value={newLightCode}
              onChange={(val) => setNewLightCode(val)}
            />

            <ObsidianDropdown
              size="sm"
              label="Acting Cue"
              options={DEFAULT_ACTING.map((a) => ({
                value: a.code,
                title: `${a.code}: ${a.name || a.cue}`,
                description: a.micro_expressions,
                badge: a.category,
              }))}
              value={newActCode}
              onChange={(val) => setNewActCode(val)}
            />

            <ObsidianDropdown
              size="sm"
              label="Motion Speed"
              options={DEFAULT_SPEEDS.map((sp) => ({
                value: sp.code,
                title: `${sp.code}: ${sp.name}`,
                description: sp.timing,
                badge: `${sp.fps}fps`,
              }))}
              value={newSpeedCode}
              onChange={(val) => setNewSpeedCode(val)}
            />

            <ObsidianDropdown
              size="sm"
              label="Duration"
              options={[
                { value: "5", title: "5.0s (Standard)", description: "Standard cinema cut length (2 shots per 10s scene)", badge: "5.0s" },
                { value: "10", title: "10.0s (Single-Shot Oner)", description: "Maximum supported shot duration (10.0s)", badge: "10.0s" },
              ]}
              value={String(newDuration)}
              onChange={(val) => setNewDuration(parseFloat(val))}
            />

            <ObsidianDropdown
              size="sm"
              label="Audio Cut Bridge"
              options={[
                { value: "NONE", title: "NONE", description: "Standard cut boundary" },
                { value: "J_CUT", title: "J_CUT", description: "Audio leads before visual cut" },
                { value: "L_CUT", title: "L_CUT", description: "Audio trails over next visual" },
                { value: "HARD_CUT", title: "HARD_CUT", description: "Crisp synchronized cut" },
              ]}
              value={newTransitionType}
              onChange={(val) => setNewTransitionType(val)}
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <div className="space-y-1">
              <label className="text-[10px] text-obsidian-muted uppercase font-bold block">
                Shot Dialogue / SFX Cue
              </label>
              <input
                type="text"
                value={newDialogue}
                onChange={(e) => setNewDialogue(e.target.value)}
                placeholder="Calibrated line or [SFX: ...] cue for this shot..."
                className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none text-[11px]"
              />
            </div>

            <div className="space-y-1">
              <label className="text-[10px] text-obsidian-muted uppercase font-bold block">
                Visual Prompt Override (Optional)
              </label>
              <input
                type="text"
                value={newPromptOverride}
                onChange={(e) => setNewPromptOverride(e.target.value)}
                placeholder="Custom framing or blocking detail override..."
                className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none text-[11px]"
              />
            </div>
          </div>

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setIsAddingShot(false)}
              className="px-3 py-1.5 rounded-lg bg-panel border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleCreateShot}
              disabled={isSubmitting}
              className="px-4 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold flex items-center gap-1.5 transition-colors disabled:opacity-50"
            >
              {isSubmitting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Plus className="w-3.5 h-3.5" />}
              <span>Save Shot</span>
            </button>
          </div>
        </div>
      )}

      {/* Shot Cards Container */}
      <div className="grid grid-cols-1 gap-3.5">
        {isLoadingShots && shots.length === 0 ? (
          <div className="p-5 rounded-xl border border-border bg-canvas/50 flex items-center justify-center gap-2 font-mono text-[11px] text-obsidian-muted">
            <Loader2 className="w-3.5 h-3.5 text-amber-500 animate-spin" />
            <span>Loading shot list &amp; optical setup...</span>
          </div>
        ) : shots.length === 0 ? (
          <div className="p-5 rounded-xl border border-dashed border-border bg-canvas/50 text-center space-y-1 font-mono text-[11px] text-obsidian-muted">
            <p className="text-obsidian-secondary font-semibold">No shots configured yet for this scene.</p>
            <p>Use Auto-Split Coverage Planner above or click &ldquo;Add Shot&rdquo; to assemble optical shots.</p>
          </div>
        ) : (
          shots.map((shot, idx) => {
            const shotNumber = shot.shot_number || idx + 1;
            const cameraCode = shot.camera_code || "#Cam 01";
            const lensCode = shot.lens_code || "#Lens 01";
            const compCode = shot.comp_code || shot.composition_code || "#Comp 01";
            const lightCode = shot.light_code || shot.lighting_code || "#Light 01";
            const actCode = shot.act_code || shot.action_code || "#Act 01";
            const speedCode = shot.speed_code || "#Speed 01";

            const cameraMeta = CAMERA_MAP.get(cameraCode);
            const lensMeta = LENS_MAP.get(lensCode);
            const compMeta = COMP_MAP.get(compCode);
            const lightMeta = LIGHT_MAP.get(lightCode);
            const actMeta = ACTING_MAP.get(actCode);
            const speedMeta = SPEED_MAP.get(speedCode);

            const shotPreviewUrl = sanitizeSceneKeyframeUrl(
              shot.preview_url ||
                (typeof shot.fg_bg_layers?.preview_url === "string" && shot.fg_bg_layers.preview_url.trim()
                  ? shot.fg_bg_layers.preview_url.trim()
                  : null)
            );
            const shotCustomBg =
              shot.custom_background ||
              (typeof shot.fg_bg_layers?.custom_background === "string" && shot.fg_bg_layers.custom_background.trim()
                ? shot.fg_bg_layers.custom_background.trim()
                : null);
            const isCustomBg = shot.background_source === "custom" || Boolean(shotCustomBg);
            const promptOverride =
              shot.prompt_override ||
              (typeof shot.fg_bg_layers?.prompt_override === "string"
                ? shot.fg_bg_layers.prompt_override
                : "");

            const batchStatus = batchShotStatuses?.[shot.id];
            const isShotBusy =
              generatingShotId === shot.id ||
              batchStatus === "queued" ||
              batchStatus === "processing";
            const busyLabel = batchStatus === "queued" ? "Queued..." : "Rendering...";

            const opticalSpecs: OpticalSpecItem[] = [
              {
                label: "Camera & Rig",
                code: cameraCode,
                primary: cameraMeta?.name || "Camera Setup",
                detail: cameraMeta?.movement || cameraMeta?.description || "Standard rig",
                icon: <Camera className="w-3 h-3" />,
              },
              {
                label: "Lens & Focal",
                code: lensCode,
                primary: lensMeta?.name || "Optical Prime",
                detail: lensMeta?.focal || lensMeta?.visual_field || "Standard prime",
                icon: <Aperture className="w-3 h-3" />,
              },
              {
                label: "Framing",
                code: compCode,
                primary: compMeta?.name || "Composition",
                detail: compMeta?.framing || compMeta?.description || "Balanced framing",
                icon: <Frame className="w-3 h-3" />,
              },
              {
                label: "Lighting",
                code: lightCode,
                primary: lightMeta?.name || "Illumination",
                detail: lightMeta?.mood || lightMeta?.mood_application || "Key illumination",
                icon: <Sun className="w-3 h-3" />,
              },
              {
                label: "Acting Cue",
                code: actCode,
                primary: actMeta?.name || actMeta?.cue || "Performance",
                detail: actMeta?.category || actMeta?.micro_expressions || "Micro-expression",
                icon: <Drama className="w-3 h-3" />,
              },
              {
                label: "Motion & FPS",
                code: speedCode,
                primary: speedMeta?.name || "Cinema Cadence",
                detail: speedMeta ? `${speedMeta.fps}fps • ${speedMeta.timing}` : "24fps standard cadence",
                icon: <Gauge className="w-3 h-3" />,
              },
            ];

            const shotErrorMsg = shotErrors[shot.id] || batchShotErrors?.[shot.id];
            const normalizedShotStatus = (shot.status || "PLANNED").trim().toUpperCase();
            const shotSegments = storedShotSegments(shot);
            const shotOner = shotIsOner(shot);
            const editChained =
              editingShotId === shot.id && editForm
                ? chainSegmentDrafts(
                    editForm.segments,
                    Math.min(
                      10,
                      Math.max(1, parseFloat(editForm.duration_seconds) || shot.duration_seconds || 5.0)
                    ),
                    editForm.is_oner
                  )
                : null;
            const isNotesExpanded = Boolean(expandedNotesShots[shot.id]);
            const hasLongNote =
              (shot.dialogue?.length || 0) > 110 || promptOverride.length > 110;

            return (
              <div
                key={shot.id}
                className="rounded-xl bg-canvas border border-border hover:border-amber-500/40 overflow-hidden flex flex-col font-mono text-xs transition-all shadow-sm"
              >
                {/* Card Header: Shot Identity, Shot Type/Duration, Status & Quick Actions */}
                <div className="px-3.5 py-2.5 bg-panel/60 border-b border-border/80 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5">
                  <div className="flex items-center gap-2.5 min-w-0 flex-1">
                    <span className="w-8 h-8 rounded-lg bg-canvas border border-amber-500/30 flex items-center justify-center font-bold text-amber-400 text-xs shrink-0 tabular-nums">
                      #{shotNumber.toString().padStart(2, "0")}
                    </span>

                    {shotPreviewUrl && (
                      <div className="relative w-14 h-8 rounded-md border border-border overflow-hidden shrink-0 group/thumb bg-panel">
                        {failedThumbUrls[shotPreviewUrl] ? (
                          <div
                            title="Preview gagal dimuat (403/404)"
                            className="w-full h-full flex items-center justify-center bg-rose-500/10 text-rose-400"
                          >
                            <AlertTriangle className="w-3.5 h-3.5" />
                          </div>
                        ) : (
                          <>
                            {/* eslint-disable-next-line @next/next/no-img-element */}
                            <img
                              src={shotPreviewUrl}
                              alt={`Shot ${shotNumber}`}
                              className="w-full h-full object-cover"
                              onError={() =>
                                setFailedThumbUrls((prev) => ({ ...prev, [shotPreviewUrl]: true }))
                              }
                            />
                            <a
                              href={shotPreviewUrl}
                              target="_blank"
                              rel="noreferrer"
                              title="Open full resolution keyframe"
                              className="absolute inset-0 bg-black/60 opacity-0 group-hover/thumb:opacity-100 flex items-center justify-center text-amber-400 transition-opacity"
                            >
                              <ExternalLink className="w-3 h-3" />
                            </a>
                          </>
                        )}
                      </div>
                    )}

                    <div className="min-w-0 flex-1 space-y-0.5">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span className="font-bold text-obsidian-primary text-xs shrink-0">
                          Shot {shotNumber}
                        </span>
                        {cameraMeta?.name && (
                          <span className="text-[11px] font-sans text-obsidian-secondary truncate min-w-0">
                            &bull; {cameraMeta.name}
                          </span>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-canvas border border-border text-[10px] text-obsidian-secondary tabular-nums leading-none">
                          <Clock className="w-2.5 h-2.5 text-amber-500 shrink-0" />
                          <span>{Number(shot.duration_seconds || 5.0).toFixed(1)}s</span>
                        </span>
                        {compMeta?.name && (
                          <span className="px-1.5 py-0.5 rounded bg-canvas border border-border/80 text-[10px] font-sans text-obsidian-muted truncate max-w-[160px] leading-none">
                            {compMeta.name}
                          </span>
                        )}
                        {shot.transition_type && shot.transition_type !== "NONE" && (
                          <span className="px-1.5 py-0.5 rounded bg-blue-500/15 border border-blue-500/30 text-blue-300 text-[9px] font-bold uppercase shrink-0 leading-none">
                            {shot.transition_type}
                          </span>
                        )}
                        {shotOner && (
                          <span className="px-1.5 py-0.5 rounded bg-amber-500/15 border border-amber-500/30 text-amber-300 text-[9px] font-bold uppercase shrink-0 leading-none">
                            Oner
                          </span>
                        )}
                        {shotSegments.length > 0 && (
                          <span className="px-1.5 py-0.5 rounded bg-canvas border border-border text-[9px] font-bold text-obsidian-secondary shrink-0 leading-none tabular-nums">
                            {shotSegments.length} seg
                          </span>
                        )}
                      </div>
                    </div>
                  </div>

                  {/* Quick Actions & Status */}
                  <div className="flex items-center justify-between sm:justify-end gap-1.5 shrink-0 pt-1 sm:pt-0 border-t sm:border-t-0 border-border/50">
                    <span
                      className={cn(
                        "h-7 inline-flex items-center px-2 rounded-md text-[9px] font-bold uppercase border tracking-wide",
                        getShotStatusBadgeClass(normalizedShotStatus)
                      )}
                    >
                      {normalizedShotStatus}
                    </span>

                    <div className="flex items-center gap-1.5 shrink-0">
                      <button
                        type="button"
                        onClick={() => handleGenerateShotPreview(shot.id)}
                        disabled={isShotBusy || isBatchGenerating}
                        className="h-7 inline-flex items-center gap-1 px-2.5 rounded-md bg-panel hover:bg-elevated border border-border text-amber-400 text-[10px] font-bold transition-all disabled:opacity-50"
                        title="Generate Shot Preview"
                      >
                        {isShotBusy ? (
                          <>
                            <Loader2 className="w-3 h-3 animate-spin" />
                            <span>{busyLabel}</span>
                          </>
                        ) : (
                          <>
                            <Sparkles className="w-3 h-3" />
                            <span>{shotPreviewUrl ? "Regen" : "Preview"}</span>
                          </>
                        )}
                      </button>

                      <button
                        type="button"
                        onClick={() => {
                          if (editingShotId === shot.id) {
                            setEditingShotId(null);
                            setEditForm(null);
                          } else {
                            handleStartEditShot(shot);
                          }
                        }}
                        className={cn(
                          "h-7 w-7 inline-flex items-center justify-center rounded-md border transition-colors",
                          editingShotId === shot.id
                            ? "text-amber-400 bg-panel border-amber-500/40"
                            : "text-obsidian-muted hover:text-amber-400 bg-panel/60 border-border/80 hover:border-amber-500/40"
                        )}
                        title="Edit Shot Optical Setup"
                        aria-label={`Edit Shot ${shotNumber}`}
                      >
                        <Edit3 className="w-3.5 h-3.5" />
                      </button>

                      {shots.length > 1 && (
                        <button
                          type="button"
                          onClick={() => handleDeleteShot(shot.id)}
                          disabled={deletingShotId === shot.id}
                          className="h-7 w-7 inline-flex items-center justify-center rounded-md bg-panel/60 border border-border/80 text-obsidian-muted hover:text-rose-400 hover:bg-rose-500/10 hover:border-rose-500/30 transition-colors disabled:opacity-50"
                          title="Delete Shot"
                          aria-label={`Delete Shot ${shotNumber}`}
                        >
                          {deletingShotId === shot.id ? (
                            <Loader2 className="w-3.5 h-3.5 animate-spin" />
                          ) : (
                            <Trash2 className="w-3.5 h-3.5" />
                          )}
                        </button>
                      )}
                    </div>
                  </div>
                </div>

                {/* Card Body: Structured Optical Grid + Notes + Background Row */}
                <div className="p-3.5 space-y-3 flex-1 flex flex-col justify-between">
                  <div className="space-y-3">
                    {/* 6-Parameter Optical Matrix Grid (2-col on sm+ so labels/values never collide) */}
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                      {opticalSpecs.map((spec) => (
                        <OpticalSpecCell
                          key={spec.label}
                          label={spec.label}
                          code={spec.code}
                          primary={spec.primary}
                          detail={spec.detail}
                          icon={spec.icon}
                        />
                      ))}
                    </div>

                    {/* Secondary Notes / Dialogue & Override */}
                    {(shot.dialogue || promptOverride) && (
                      <div className="space-y-1.5">
                        {shot.dialogue && (
                          <div
                            className="flex items-start gap-2 px-2.5 py-2 rounded-lg bg-amber-500/5 border border-amber-500/20 text-[11px] text-amber-200/90 min-w-0"
                            title={shot.dialogue}
                          >
                            <MessageSquareText className="w-3.5 h-3.5 text-amber-400 shrink-0 mt-0.5" />
                            <p
                              className={cn(
                                "italic font-sans leading-relaxed break-words min-w-0 flex-1",
                                !isNotesExpanded && "line-clamp-2"
                              )}
                            >
                              &ldquo;{shot.dialogue}&rdquo;
                            </p>
                          </div>
                        )}
                        {promptOverride && (
                          <div
                            className="flex items-start gap-2 px-2.5 py-2 rounded-lg bg-blue-500/5 border border-blue-500/20 text-[11px] text-blue-200/90 min-w-0"
                            title={promptOverride}
                          >
                            <SlidersHorizontal className="w-3.5 h-3.5 text-blue-400 shrink-0 mt-0.5" />
                            <p
                              className={cn(
                                "font-sans leading-relaxed break-words min-w-0 flex-1",
                                !isNotesExpanded && "line-clamp-2"
                              )}
                            >
                              <span className="font-mono font-bold text-blue-300 uppercase text-[10px] mr-1">
                                Override:
                              </span>
                              {promptOverride}
                            </p>
                          </div>
                        )}
                        {hasLongNote && (
                          <div className="flex justify-end">
                            <button
                              type="button"
                              onClick={() =>
                                setExpandedNotesShots((prev) => ({
                                  ...prev,
                                  [shot.id]: !isNotesExpanded,
                                }))
                              }
                              className="text-[10px] text-obsidian-muted hover:text-amber-400 underline"
                            >
                              {isNotesExpanded ? "Collapse notes" : "Show full notes"}
                            </button>
                          </div>
                        )}
                      </div>
                    )}
                  </div>

                  {/* Stored Time Segments Summary */}
                  {shotSegments.length > 0 && (
                    <div className="space-y-1">
                      {shotSegments.map((seg, segIdx) => (
                        <div
                          key={`${shot.id}-seg-${segIdx}`}
                          className="flex items-center gap-2 px-2 py-1 rounded bg-panel border border-border/70 text-[10px] min-w-0"
                          title={String(seg.action || "")}
                        >
                          <span className="px-1 py-0.5 rounded bg-amber-500/10 text-amber-300 font-bold tabular-nums shrink-0 leading-none">
                            {formatShotSegmentRange(Number(seg.start_sec || 0), Number(seg.end_sec || 0))}
                          </span>
                          <span className="text-obsidian-secondary truncate min-w-0 flex-1">
                            {String(seg.action || "(no action)")}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}

                  {/* Background Inheritance & Override Footer */}
                  <div className="pt-2.5 border-t border-border/60 space-y-2 text-[10px]">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0 flex-1">
                        <span className="inline-flex items-center gap-1 text-obsidian-muted uppercase font-semibold shrink-0">
                          <Layers className="w-3 h-3" />
                          <span>BG:</span>
                        </span>
                        {isCustomBg ? (
                          <div className="flex items-center gap-1.5 min-w-0 flex-1">
                            <span
                              className="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase bg-amber-500/10 text-amber-400 border border-amber-500/30 shrink-0"
                              title={shotCustomBg || undefined}
                            >
                              Custom
                            </span>
                            {shotCustomBg && (
                              <a
                                href={shotCustomBg}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-flex items-center gap-1 text-[10px] text-obsidian-secondary hover:text-amber-300 truncate min-w-0 flex-1"
                                title={shotCustomBg}
                              >
                                <span className="truncate">{shotCustomBg}</span>
                                <ExternalLink className="w-2.5 h-2.5 shrink-0" />
                              </a>
                            )}
                          </div>
                        ) : (
                          <span className="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase bg-blue-500/10 text-blue-400 border border-blue-500/30 shrink-0">
                            Inherited
                          </span>
                        )}
                      </div>

                      <div className="flex items-center gap-2 shrink-0">
                        {isCustomBg && (
                          <button
                            type="button"
                            onClick={() => handleResetBackground(shot.id)}
                            disabled={resettingBgShotId === shot.id}
                            className="text-[10px] text-amber-400 hover:text-amber-300 underline font-medium cursor-pointer"
                            title="Reset override to auto-inherit from Scene background"
                          >
                            {resettingBgShotId === shot.id ? "Resetting..." : "Reset Override"}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => {
                            if (editingBgShotId === shot.id) {
                              setEditingBgShotId(null);
                              setCustomBgInput("");
                            } else {
                              setEditingBgShotId(shot.id);
                              setCustomBgInput(shotCustomBg || shot.effective_background_url || "");
                            }
                          }}
                          className="text-[10px] text-obsidian-muted hover:text-obsidian-primary underline cursor-pointer"
                          title="Set custom background override for this shot"
                        >
                          {editingBgShotId === shot.id ? "Close" : isCustomBg ? "Change" : "Override"}
                        </button>
                      </div>
                    </div>

                    {editingBgShotId === shot.id && (
                      <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2 p-2 rounded-lg bg-panel border border-border">
                        <input
                          type="text"
                          value={customBgInput}
                          onChange={(e) => setCustomBgInput(e.target.value)}
                          placeholder="/media/images/... or https://..."
                          className="flex-1 min-w-0 px-2.5 py-1 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none text-[11px]"
                        />
                        <div className="flex items-center justify-end gap-1.5 shrink-0">
                          <button
                            type="button"
                            onClick={() => {
                              setEditingBgShotId(null);
                              setCustomBgInput("");
                            }}
                            className="px-2 py-1 rounded bg-canvas border border-border text-obsidian-secondary hover:text-obsidian-primary text-[10px]"
                          >
                            Cancel
                          </button>
                          <button
                            type="button"
                            onClick={() => handleSetCustomBackground(shot.id, customBgInput)}
                            disabled={savingBgShotId === shot.id || !customBgInput.trim()}
                            className="px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-[10px] disabled:opacity-50"
                          >
                            {savingBgShotId === shot.id ? "Saving..." : "Apply BG"}
                          </button>
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Inline Edit Form */}
                  {editingShotId === shot.id && editForm && (
                    <div className="p-3 rounded-lg bg-panel border border-amber-500/40 space-y-3 text-[11px] font-mono">
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Camera</span>
                          <select
                            value={editForm.camera_code}
                            onChange={(e) => setEditForm({ ...editForm, camera_code: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                          >
                            {DEFAULT_CAMERAS.map((c) => (
                              <option key={c.code} value={c.code}>{c.code}: {c.name}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Lens</span>
                          <select
                            value={editForm.lens_code}
                            onChange={(e) => setEditForm({ ...editForm, lens_code: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                          >
                            {DEFAULT_LENSES.map((l) => (
                              <option key={l.code} value={l.code}>{l.code}: {l.name}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Composition</span>
                          <select
                            value={editForm.comp_code}
                            onChange={(e) => setEditForm({ ...editForm, comp_code: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                          >
                            {DEFAULT_COMPOSITIONS.map((cp) => (
                              <option key={cp.code} value={cp.code}>{cp.code}: {cp.name}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Lighting</span>
                          <select
                            value={editForm.light_code}
                            onChange={(e) => setEditForm({ ...editForm, light_code: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                          >
                            {DEFAULT_LIGHTING.map((lg) => (
                              <option key={lg.code} value={lg.code}>{lg.code}: {lg.name}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Acting Cue</span>
                          <select
                            value={editForm.act_code}
                            onChange={(e) => setEditForm({ ...editForm, act_code: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                          >
                            {DEFAULT_ACTING.map((a) => (
                              <option key={a.code} value={a.code}>{a.code}: {a.name || a.cue}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Motion Speed</span>
                          <select
                            value={editForm.speed_code}
                            onChange={(e) => setEditForm({ ...editForm, speed_code: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                          >
                            {DEFAULT_SPEEDS.map((sp) => (
                              <option key={sp.code} value={sp.code}>{sp.code}: {sp.name}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Audio Cut</span>
                          <select
                            value={editForm.transition_type}
                            onChange={(e) => setEditForm({ ...editForm, transition_type: e.target.value })}
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                          >
                            {["NONE", "J_CUT", "L_CUT", "HARD_CUT"].map((t) => (
                              <option key={t} value={t}>{t}</option>
                            ))}
                          </select>
                        </label>

                        <label className="space-y-1 block min-w-0">
                          <span className="text-[9px] uppercase text-obsidian-muted block">Duration (s)</span>
                          <input
                            type="number"
                            min={1}
                            max={10}
                            step={0.5}
                            value={editForm.duration_seconds}
                            onChange={(e) =>
                              setEditForm({
                                ...editForm,
                                duration_seconds: e.target.value,
                              })
                            }
                            className="w-full min-w-0 px-2 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                          />
                        </label>
                      </div>

                      <div className="space-y-2">
                        <label className="space-y-1 block">
                          <span className="text-[9px] uppercase text-obsidian-muted block">
                            Shot Dialogue / SFX Cue
                          </span>
                          <input
                            type="text"
                            value={editForm.dialogue}
                            onChange={(e) => setEditForm({ ...editForm, dialogue: e.target.value })}
                            placeholder="Shot dialogue / SFX cue..."
                            className="w-full px-2.5 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                          />
                        </label>
                        <label className="space-y-1 block">
                          <span className="text-[9px] uppercase text-obsidian-muted block">
                            Prompt Override (Optional)
                          </span>
                          <input
                            type="text"
                            value={editForm.prompt_override}
                            onChange={(e) => setEditForm({ ...editForm, prompt_override: e.target.value })}
                            placeholder="Prompt override (optional)..."
                            className="w-full px-2.5 py-1.5 rounded bg-canvas border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                          />
                        </label>
                      </div>

                      {/* Time Segments Editor (auto-chained; last segment absorbs drift) */}
                      <div className="space-y-2 pt-2 border-t border-border/60">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="text-[9px] uppercase text-obsidian-muted font-bold">
                            Time Segments
                          </span>
                          <div className="flex items-center gap-2">
                            <label className="flex items-center gap-1.5 text-[10px] text-obsidian-secondary cursor-pointer">
                              <input
                                type="checkbox"
                                checked={editForm.is_oner}
                                onChange={(e) =>
                                  setEditForm({ ...editForm, is_oner: e.target.checked })
                                }
                                className="accent-amber-500"
                              />
                              <span>Oner shot</span>
                            </label>
                            <button
                              type="button"
                              onClick={handleAddSegment}
                              className="px-2 py-1 rounded bg-canvas border border-border text-amber-400 text-[10px] font-bold flex items-center gap-1 hover:border-amber-500/40"
                              title="Split the last segment into two beats"
                            >
                              <Plus className="w-3 h-3" />
                              <span>Add Segment</span>
                            </button>
                          </div>
                        </div>
                        <p className="text-[9px] text-obsidian-muted leading-snug">
                          Ranges chain automatically and always end at the shot duration; the last
                          segment absorbs rounding drift. Each segment must stay at least 1.0s.
                          {editForm.is_oner
                            ? " Oner: segment camera/lens overrides are saved."
                            : " Camera/lens are locked to this shot unless the shot is marked Oner."}
                        </p>
                        {editChained?.error && (
                          <div className="px-2 py-1 rounded bg-rose-500/10 border border-rose-500/30 text-rose-400 text-[10px]">
                            {editChained.error}
                          </div>
                        )}
                        {editForm.segments.map((seg, segIdx) => {
                          const range = editChained?.ranges[segIdx];
                          const isLastSeg = segIdx === editForm.segments.length - 1;
                          const shownDuration = range
                            ? round2(range.end - range.start)
                            : seg.duration;
                          return (
                            <div
                              key={segIdx}
                              className="p-2 rounded-lg bg-canvas border border-border space-y-1.5"
                            >
                              <div className="flex items-center gap-2">
                                <span className="px-1.5 py-0.5 rounded bg-amber-500/10 border border-amber-500/30 text-amber-300 font-bold tabular-nums shrink-0 leading-none">
                                  {range ? formatShotSegmentRange(range.start, range.end) : "—"}
                                </span>
                                <label className="flex items-center gap-1 text-[9px] uppercase text-obsidian-muted">
                                  <span>Dur (s)</span>
                                  <input
                                    type="number"
                                    min={1}
                                    max={10}
                                    step={0.1}
                                    value={shownDuration}
                                    disabled={isLastSeg}
                                    title={
                                      isLastSeg
                                        ? "Last segment duration is automatic (absorbs drift)"
                                        : undefined
                                    }
                                    onChange={(e) =>
                                      updateSegmentDraft(segIdx, {
                                        duration: parseFloat(e.target.value) || 0,
                                      })
                                    }
                                    className="w-16 px-1.5 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none disabled:opacity-60 tabular-nums"
                                  />
                                </label>
                                {isLastSeg && (
                                  <span className="text-[9px] text-obsidian-muted">auto drift</span>
                                )}
                                <span className="flex-1" />
                                <button
                                  type="button"
                                  onClick={() => handleRemoveSegment(segIdx)}
                                  disabled={editForm.segments.length <= 1}
                                  className="p-1 rounded bg-panel border border-border text-obsidian-muted hover:text-rose-400 disabled:opacity-40 shrink-0"
                                  title="Remove segment (its duration moves to the previous segment)"
                                  aria-label={`Remove segment ${segIdx + 1}`}
                                >
                                  <Trash2 className="w-3 h-3" />
                                </button>
                              </div>
                              <input
                                type="text"
                                value={seg.action}
                                onChange={(e) => updateSegmentDraft(segIdx, { action: e.target.value })}
                                placeholder="Segment action / beat..."
                                className="w-full px-2 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                              />
                              <div className="grid grid-cols-1 sm:grid-cols-3 gap-1.5">
                                <input
                                  type="text"
                                  value={seg.camera_motion}
                                  onChange={(e) =>
                                    updateSegmentDraft(segIdx, { camera_motion: e.target.value })
                                  }
                                  placeholder="Camera motion..."
                                  className="w-full min-w-0 px-2 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                                />
                                <select
                                  value={seg.speed_code}
                                  onChange={(e) =>
                                    updateSegmentDraft(segIdx, { speed_code: e.target.value })
                                  }
                                  className="w-full min-w-0 px-2 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                                  title="Segment speed"
                                >
                                  {DEFAULT_SPEEDS.map((sp) => (
                                    <option key={sp.code} value={sp.code}>{sp.code}: {sp.name}</option>
                                  ))}
                                </select>
                                <input
                                  type="text"
                                  value={seg.dialogue}
                                  onChange={(e) =>
                                    updateSegmentDraft(segIdx, { dialogue: e.target.value })
                                  }
                                  placeholder="Segment dialogue..."
                                  className="w-full min-w-0 px-2 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none"
                                />
                              </div>
                              {editForm.is_oner && (
                                <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
                                  <select
                                    value={seg.camera_code}
                                    onChange={(e) =>
                                      updateSegmentDraft(segIdx, { camera_code: e.target.value })
                                    }
                                    className="w-full min-w-0 px-2 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                                    title="Segment camera (Oner only)"
                                  >
                                    {DEFAULT_CAMERAS.map((c) => (
                                      <option key={c.code} value={c.code}>{c.code}: {c.name}</option>
                                    ))}
                                  </select>
                                  <select
                                    value={seg.lens_code}
                                    onChange={(e) =>
                                      updateSegmentDraft(segIdx, { lens_code: e.target.value })
                                    }
                                    className="w-full min-w-0 px-2 py-1 rounded bg-panel border border-border text-obsidian-primary focus:border-amber-500 focus:outline-none truncate"
                                    title="Segment lens (Oner only)"
                                  >
                                    {DEFAULT_LENSES.map((l) => (
                                      <option key={l.code} value={l.code}>{l.code}: {l.name}</option>
                                    ))}
                                  </select>
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>

                      <div className="flex justify-end gap-2 pt-1">
                        <button
                          type="button"
                          onClick={() => {
                            setEditingShotId(null);
                            setEditForm(null);
                          }}
                          className="px-2.5 py-1 rounded bg-canvas border border-border text-obsidian-secondary hover:text-obsidian-primary flex items-center gap-1"
                        >
                          <X className="w-3 h-3" />
                          <span>Cancel</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => handleSaveEditShot(shot.id)}
                          disabled={isSavingEdit}
                          className="px-3 py-1 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold flex items-center gap-1 disabled:opacity-50"
                        >
                          {isSavingEdit ? (
                            <Loader2 className="w-3 h-3 animate-spin" />
                          ) : (
                            <Check className="w-3 h-3" />
                          )}
                          <span>Save Shot</span>
                        </button>
                      </div>
                    </div>
                  )}

                  {shotErrorMsg && (
                    <div className="px-2.5 py-1.5 rounded bg-rose-500/10 border border-rose-500/30 text-rose-400 text-[10px] flex items-start gap-1.5">
                      <AlertTriangle className="w-3 h-3 shrink-0 mt-0.5" />
                      <span className="break-words">{shotErrorMsg}</span>
                    </div>
                  )}
                </div>
              </div>
            );
          })
        )}
      </div>
    </div>
  );
}
