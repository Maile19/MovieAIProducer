"use client";

import React, { useState, useEffect, useMemo, useRef, useCallback } from "react";
import Link from "next/link";
import {
  Play,
  Pause,
  RotateCcw,
  FastForward,
  Rewind,
  SkipBack,
  SkipForward,
  Volume2,
  VolumeX,
  Columns,
  Eye,
  Layers,
  Film,
  Camera,
  Sparkles,
  Loader2,
  Captions,
  Move,
  Repeat,
  Video,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { Character, Scene, Shot, resolveMediaUrl } from "@/lib/api";

export type AspectRatioType = "2.39:1" | "16:9" | "9:16";
export type ViewportMode = "dual" | "a_roll" | "b_roll";
export type PlaybackScope = "scene" | "all";

export interface TimelineSegment {
  id: string;
  sceneId: string;
  sceneNumber: number;
  sceneSlugline: string;
  shotId: string | null;
  shotNumber: number | null;
  label: string;
  startSeconds: number;
  endSeconds: number;
  durationSeconds: number;
  previewUrl: string | null;
  previewProvider: string | null;
  videoUrl: string | null;
  cameraCode: string;
  lightingCode: string;
  dialogue: string | null;
  characterIdHint: string | null;
  characterNameHint: string | null;
  scene: Scene | null;
  shot: Shot | null;
}

interface DualViewportPlayerProps {
  aspectRatio: AspectRatioType;
  onChangeAspectRatio: (ratio: AspectRatioType) => void;
  currentSceneTitle?: string;
  styleCode?: string;
  cameraCode?: string;
  lightingCode?: string;
  previewUrl?: string | null;
  previewProvider?: string | null;
  onGeneratePreview?: (target?: { sceneId?: string | null; shotId?: string | null }) => void;
  isLoadingPreview?: boolean;
  previewProgress?: {
    status: string;
    label: string;
    elapsedSec: number;
    jobId?: string;
    accountId?: number | null;
  } | null;
  previewOverride?: { key: string; url: string; provider: string } | null;
  liveStatus?: {
    workerStatus: string;
    workerHealthy: boolean;
    socksHealthy: boolean;
    socksLatencyMs?: number | null;
    socksDetail?: string;
  } | null;
  characterList?: Character[];
  activeCharacterId?: string | null;
  onSelectCharacter?: (characterId: string) => void;
  projectId?: string;
  previewError?: string | null;
  previewNotice?: string | null;
  qcStatus?: string | null;
  qcScore?: number | null;
  // Hybrid Animatic & Video-Ready Timeline Props
  scenes?: Scene[];
  activeSceneId?: string | null;
  shots?: Shot[];
  shotsByScene?: Record<string, Shot[]>;
  activeShotId?: string | null;
  onSelectScene?: (sceneId: string) => void;
  onActiveShotChange?: (shot: Shot | null) => void;
  onPlaybackScopeChange?: (scope: PlaybackScope) => void;
}

function getProviderBadge(provider?: string | null): { label: string; className: string } | null {
  if (!provider) return null;
  const p = provider.toLowerCase();
  if (p.includes("google_flow") || p.includes("google-flow") || p.includes("googleflow")) {
    return {
      label: "Google Flow",
      className: "bg-sky-500/20 text-sky-300 border-sky-500/40",
    };
  }
  if (p.includes("muse_image") || p.includes("meta-muse") || p.includes("muse-image")) {
    return {
      label: "Muse Image",
      className: "bg-emerald-500/20 text-emerald-300 border-emerald-500/40",
    };
  }
  if (p.includes("mock") || p.includes("offline") || p.includes("local")) {
    return {
      label: "Offline Fallback",
      className: "bg-amber-500/20 text-amber-300 border-amber-500/40",
    };
  }
  return {
    label: provider,
    className: "bg-purple-500/20 text-purple-300 border-purple-500/40",
  };
}

function normalizeDuration(raw: unknown, fallback = 5.0): number {
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
    return raw;
  }
  return fallback;
}

function pickNonEmptyString(...values: unknown[]): string | null {
  for (const v of values) {
    if (typeof v === "string" && v.trim()) {
      return v.trim();
    }
  }
  return null;
}

function extractShotPreviewUrl(
  shot?: Shot | null,
  scene?: Scene | null,
  fallbackPreviewUrl?: string | null
): string | null {
  const raw = pickNonEmptyString(
    shot?.preview_url,
    shot?.fg_bg_layers?.preview_url,
    shot?.custom_background,
    shot?.fg_bg_layers?.custom_background,
    shot?.effective_background_url,
    scene?.preview_url,
    fallbackPreviewUrl
  );
  return resolveMediaUrl(raw);
}

function extractShotVideoUrl(shot?: Shot | null, scene?: Scene | null): string | null {
  const raw = pickNonEmptyString(
    shot?.video_url,
    shot?.fg_bg_layers?.video_url,
    scene?.video_url
  );
  return resolveMediaUrl(raw);
}

function resolveMatchedCharacterId(
  segment: TimelineSegment,
  characterList?: Character[]
): string | null {
  if (!characterList || characterList.length === 0) return null;

  // 1. Explicit character_id match
  if (segment.characterIdHint) {
    const byId = characterList.find((c) => c.id === segment.characterIdHint);
    if (byId) return byId.id;
  }

  // 2. Explicit character name / speaking_character match
  if (segment.characterNameHint) {
    const hintLower = segment.characterNameHint.trim().toLowerCase();
    if (hintLower && hintLower !== "none" && hintLower !== "n/a") {
      const exact = characterList.find((c) => c.name.trim().toLowerCase() === hintLower);
      if (exact) return exact.id;
      const partial = characterList.find((c) => {
        const cn = c.name.trim().toLowerCase();
        return cn.length >= 2 && (hintLower.includes(cn) || cn.includes(hintLower));
      });
      if (partial) return partial.id;
    }
  }

  // 3. Dialogue speaker prefix ("NAME: line" or "NAME (VO): line")
  const dialogueText = segment.dialogue || "";
  if (dialogueText.trim()) {
    const prefixMatch = dialogueText.trim().match(/^([A-Za-z0-9_ .-]{2,40}?)(?:\s*\([^)]*\))?\s*:/);
    if (prefixMatch?.[1]) {
      const speakerLower = prefixMatch[1].trim().toLowerCase();
      const byPrefix = characterList.find((c) => {
        const cn = c.name.trim().toLowerCase();
        return cn === speakerLower || cn.split(/\s+/)[0] === speakerLower;
      });
      if (byPrefix) return byPrefix.id;
    }
  }

  // 4. Narrative / dialogue / slugline mention scan (longest name first)
  const haystack = [
    dialogueText,
    segment.scene?.narrative_goal || "",
    segment.sceneSlugline || "",
  ]
    .join(" ")
    .toLowerCase();

  if (haystack.trim()) {
    const sortedByLength = [...characterList].sort(
      (a, b) => b.name.trim().length - a.name.trim().length
    );
    for (const char of sortedByLength) {
      const fullName = char.name.trim().toLowerCase();
      if (!fullName) continue;
      if (haystack.includes(fullName)) {
        return char.id;
      }
      const firstName = fullName.split(/\s+/)[0];
      if (firstName && firstName.length >= 3) {
        const escaped = firstName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        const re = new RegExp(`\\b${escaped}\\b`, "i");
        if (re.test(haystack)) {
          return char.id;
        }
      }
    }
  }

  return null;
}

function getKenBurnsAnimation(cameraCode?: string | null, index = 0): string {
  const code = (cameraCode || "").trim().toUpperCase();
  if (["#CAM 01", "#CAM 02", "#CAM 19", "#CAM 24", "#CAM 26", "#CAM 34"].includes(code)) {
    return "kb-dolly-in";
  }
  if (["#CAM 07", "#CAM 08", "#CAM 20", "#CAM 33"].includes(code)) {
    return "kb-dolly-out";
  }
  if (["#CAM 18", "#CAM 22", "#CAM 30"].includes(code)) {
    return "kb-pan-left";
  }
  if (["#CAM 11", "#CAM 16", "#CAM 23", "#CAM 31"].includes(code)) {
    return "kb-pan-right";
  }
  if (["#CAM 09", "#CAM 10", "#CAM 13", "#CAM 21"].includes(code)) {
    return "kb-crane-up";
  }
  if (code === "#CAM 14") {
    return "kb-crane-down";
  }
  if (["#CAM 15", "#CAM 25", "#CAM 28"].includes(code)) {
    return "kb-handheld";
  }
  const fallbackPool = ["kb-subtle", "kb-pan-left", "kb-pan-right", "kb-dolly-in"];
  return fallbackPool[index % fallbackPool.length];
}

function formatTimecode(sec: number): string {
  const safeSec = Math.max(0, Number.isFinite(sec) ? sec : 0);
  const totalFrames = Math.floor(safeSec * 24 + 1e-6);
  const frames = totalFrames % 24;
  const totalWholeSeconds = Math.floor(totalFrames / 24);
  const seconds = totalWholeSeconds % 60;
  const minutes = Math.floor(totalWholeSeconds / 60) % 60;
  const hours = Math.floor(totalWholeSeconds / 3600);
  return `${hours.toString().padStart(2, "0")}:${minutes
    .toString()
    .padStart(2, "0")}:${seconds.toString().padStart(2, "0")}:${frames
    .toString()
    .padStart(2, "0")}`;
}

function buildTimelineSegments(params: {
  playbackScope: PlaybackScope;
  scenes?: Scene[];
  activeSceneId?: string | null;
  shots?: Shot[];
  shotsByScene?: Record<string, Shot[]>;
  fallbackPreviewUrl?: string | null;
  fallbackPreviewProvider?: string | null;
  fallbackCameraCode: string;
  fallbackLightingCode: string;
  currentSceneTitle: string;
}): { segments: TimelineSegment[]; totalDuration: number } {
  const {
    playbackScope,
    scenes,
    activeSceneId,
    shots,
    shotsByScene,
    fallbackPreviewUrl,
    fallbackPreviewProvider,
    fallbackCameraCode,
    fallbackLightingCode,
    currentSceneTitle,
  } = params;

  const rawItems: Array<Omit<TimelineSegment, "startSeconds" | "endSeconds">> = [];

  const appendSceneWithShots = (scene: Scene, sceneShots: Shot[]) => {
    const sortedShots = [...sceneShots].sort((a, b) => (a.shot_number ?? 0) - (b.shot_number ?? 0));
    if (sortedShots.length > 0) {
      for (const sh of sortedShots) {
        const layers = (sh.fg_bg_layers || {}) as Record<string, unknown>;
        const dur = normalizeDuration(sh.duration_seconds, 5.0);
        const scNumStr = scene.scene_number.toString().padStart(2, "0");
        rawItems.push({
          id: `shot-${sh.id}`,
          sceneId: scene.id,
          sceneNumber: scene.scene_number,
          sceneSlugline: scene.slugline,
          shotId: sh.id,
          shotNumber: sh.shot_number,
          label: `SC ${scNumStr} • Shot ${sh.shot_number}`,
          durationSeconds: dur,
          previewUrl: extractShotPreviewUrl(sh, scene, fallbackPreviewUrl),
          previewProvider:
            pickNonEmptyString(sh.preview_provider, layers.preview_provider, scene.preview_provider) ||
            fallbackPreviewProvider ||
            null,
          videoUrl: extractShotVideoUrl(sh, scene),
          cameraCode: pickNonEmptyString(sh.camera_code, scene.camera_code) || fallbackCameraCode,
          lightingCode:
            pickNonEmptyString(sh.light_code, sh.lighting_code, scene.lighting_code) || fallbackLightingCode,
          dialogue: pickNonEmptyString(sh.dialogue, scene.dialogue),
          characterIdHint: pickNonEmptyString(sh.character_id, layers.character_id, scene.character_id),
          characterNameHint: pickNonEmptyString(
            sh.speaking_character,
            layers.speaking_character,
            layers.character_name,
            scene.speaking_character
          ),
          scene,
          shot: sh,
        });
      }
      return;
    }

    const dur = normalizeDuration(scene.duration_target, 5.0);
    const scNumStr = scene.scene_number.toString().padStart(2, "0");
    rawItems.push({
      id: `scene-${scene.id}`,
      sceneId: scene.id,
      sceneNumber: scene.scene_number,
      sceneSlugline: scene.slugline,
      shotId: null,
      shotNumber: null,
      label: `SC ${scNumStr} • ${scene.slugline}`,
      durationSeconds: dur,
      previewUrl: resolveMediaUrl(pickNonEmptyString(scene.preview_url, fallbackPreviewUrl)),
      previewProvider: pickNonEmptyString(scene.preview_provider, fallbackPreviewProvider),
      videoUrl: resolveMediaUrl(pickNonEmptyString(scene.video_url)),
      cameraCode: pickNonEmptyString(scene.camera_code) || fallbackCameraCode,
      lightingCode: pickNonEmptyString(scene.lighting_code) || fallbackLightingCode,
      dialogue: pickNonEmptyString(scene.dialogue),
      characterIdHint: pickNonEmptyString(scene.character_id),
      characterNameHint: pickNonEmptyString(scene.speaking_character),
      scene,
      shot: null,
    });
  };

  if (playbackScope === "all" && scenes && scenes.length > 0) {
    for (const sc of scenes) {
      const cached = shotsByScene?.[sc.id];
      const scShots =
        sc.id === activeSceneId && shots && shots.length > 0
          ? shots
          : cached && cached.length > 0
          ? cached
          : [];
      appendSceneWithShots(sc, scShots);
    }
  } else {
    const activeScene =
      (activeSceneId ? scenes?.find((s) => s.id === activeSceneId) : null) || scenes?.[0] || null;
    if (activeScene) {
      const scShots =
        shots && shots.length > 0
          ? shots
          : shotsByScene?.[activeScene.id] || [];
      appendSceneWithShots(activeScene, scShots);
    } else if (shots && shots.length > 0) {
      const sorted = [...shots].sort((a, b) => (a.shot_number ?? 0) - (b.shot_number ?? 0));
      for (const sh of sorted) {
        const layers = (sh.fg_bg_layers || {}) as Record<string, unknown>;
        rawItems.push({
          id: `shot-${sh.id}`,
          sceneId: sh.scene_id,
          sceneNumber: 1,
          sceneSlugline: currentSceneTitle,
          shotId: sh.id,
          shotNumber: sh.shot_number,
          label: `Shot ${sh.shot_number}`,
          durationSeconds: normalizeDuration(sh.duration_seconds, 5.0),
          previewUrl: extractShotPreviewUrl(sh, null, fallbackPreviewUrl),
          previewProvider:
            pickNonEmptyString(sh.preview_provider, layers.preview_provider, fallbackPreviewProvider),
          videoUrl: extractShotVideoUrl(sh, null),
          cameraCode: pickNonEmptyString(sh.camera_code) || fallbackCameraCode,
          lightingCode: pickNonEmptyString(sh.light_code, sh.lighting_code) || fallbackLightingCode,
          dialogue: pickNonEmptyString(sh.dialogue),
          characterIdHint: pickNonEmptyString(sh.character_id, layers.character_id),
          characterNameHint: pickNonEmptyString(
            sh.speaking_character,
            layers.speaking_character,
            layers.character_name
          ),
          scene: null,
          shot: sh,
        });
      }
    } else {
      rawItems.push({
        id: "fallback-master",
        sceneId: activeSceneId || "default",
        sceneNumber: 1,
        sceneSlugline: currentSceneTitle,
        shotId: null,
        shotNumber: null,
        label: currentSceneTitle,
        durationSeconds: 5.0,
        previewUrl: resolveMediaUrl(fallbackPreviewUrl),
        previewProvider: fallbackPreviewProvider || null,
        videoUrl: null,
        cameraCode: fallbackCameraCode,
        lightingCode: fallbackLightingCode,
        dialogue: null,
        characterIdHint: null,
        characterNameHint: null,
        scene: null,
        shot: null,
      });
    }
  }

  let cursor = 0;
  const segments: TimelineSegment[] = rawItems.map((item) => {
    const startSeconds = cursor;
    const endSeconds = cursor + item.durationSeconds;
    cursor = endSeconds;
    return {
      ...item,
      startSeconds,
      endSeconds,
    };
  });

  return { segments, totalDuration: cursor };
}

export default function DualViewportPlayer({
  aspectRatio,
  onChangeAspectRatio,
  currentSceneTitle = "No Active Scene Selected",
  styleCode = "#Style 01",
  cameraCode = "#Cam 01",
  lightingCode = "#Light 01",
  previewUrl,
  previewProvider,
  onGeneratePreview,
  isLoadingPreview = false,
  previewProgress,
  previewOverride,
  liveStatus,
  previewNotice,
  characterList,
  activeCharacterId,
  onSelectCharacter,
  projectId,
  previewError,
  qcStatus,
  qcScore,
  scenes,
  activeSceneId,
  shots,
  shotsByScene,
  activeShotId,
  onSelectScene,
  onActiveShotChange,
  onPlaybackScopeChange,
}: DualViewportPlayerProps) {
  const [isPlaying, setIsPlaying] = useState(false);
  const [viewportMode, setViewportMode] = useState<ViewportMode>("dual");
  const [playbackScope, setPlaybackScope] = useState<PlaybackScope>("scene");
  const [timecodeSeconds, setTimecodeSeconds] = useState(0);
  const [playbackSpeed, setPlaybackSpeed] = useState<number>(1.0);
  const [isLooping, setIsLooping] = useState(false);
  const [isMuted, setIsMuted] = useState(false);
  const [isMotionEnabled, setIsMotionEnabled] = useState(true);
  const [showSubtitles, setShowSubtitles] = useState(true);
  const [lastTransportKey, setLastTransportKey] = useState<string | null>(null);
  const [hoveredSegmentId, setHoveredSegmentId] = useState<string | null>(null);
  const [charImgError, setCharImgError] = useState(false);
  const [aRollImgError, setARollImgError] = useState(false);
  const [videoLoadError, setVideoLoadError] = useState(false);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const lastExternalSceneIdRef = useRef<string | null | undefined>(activeSceneId);
  const lastNotifiedSegmentKeyRef = useRef<string | null>(null);
  const lastSyncedCharSegKeyRef = useRef<string | null>(null);
  const pendingScopeAnchorRef = useRef<{
    sceneId: string;
    shotId: string | null;
    localOffset: number;
  } | null>(null);

  const { segments, totalDuration } = useMemo(
    () =>
      buildTimelineSegments({
        playbackScope,
        scenes,
        activeSceneId,
        shots,
        shotsByScene,
        fallbackPreviewUrl: previewUrl,
        fallbackPreviewProvider: previewProvider,
        fallbackCameraCode: cameraCode,
        fallbackLightingCode: lightingCode,
        currentSceneTitle,
      }),
    [
      playbackScope,
      scenes,
      activeSceneId,
      shots,
      shotsByScene,
      previewUrl,
      previewProvider,
      cameraCode,
      lightingCode,
      currentSceneTitle,
    ]
  );

  const safeTotalDuration = Math.max(0.1, totalDuration);

  // Determine active segment from timecodeSeconds
  const activeSegmentIndex = useMemo(() => {
    if (segments.length === 0) return 0;
    const clamped = Math.max(0, Math.min(timecodeSeconds, safeTotalDuration));
    for (let i = 0; i < segments.length; i++) {
      if (clamped < segments[i].endSeconds - 1e-4) {
        return i;
      }
    }
    return segments.length - 1;
  }, [segments, timecodeSeconds, safeTotalDuration]);

  const activeSegment = segments[activeSegmentIndex];
  const activeFrame = Math.floor(Math.max(0, timecodeSeconds) * 24 + 1e-6);

  const activeVideoUrl = useMemo(() => {
    if (!activeSegment?.videoUrl || videoLoadError) return null;
    return activeSegment.videoUrl;
  }, [activeSegment?.videoUrl, videoLoadError]);

  const segmentOverride =
    previewOverride &&
    activeSegment &&
    (previewOverride.key === activeSegment.shotId || previewOverride.key === activeSegment.sceneId)
      ? previewOverride
      : null;
  const activePreviewUrl = segmentOverride?.url ?? activeSegment?.previewUrl ?? resolveMediaUrl(previewUrl);
  const activeProvider = segmentOverride?.provider ?? activeSegment?.previewProvider ?? previewProvider;
  const activeCameraCode = activeSegment?.cameraCode || cameraCode;
  const activeLightingCode = activeSegment?.lightingCode || lightingCode;
  const activeDialogue = activeSegment?.dialogue || null;
  const hasActiveVisual = Boolean(activeVideoUrl || (activePreviewUrl && !aRollImgError));

  const headerSceneTitle = useMemo(() => {
    if (activeSegment?.scene) {
      const sc = activeSegment.scene;
      return `SCENE ${sc.scene_number.toString().padStart(2, "0")} — ${sc.slugline}`;
    }
    return currentSceneTitle;
  }, [activeSegment, currentSceneTitle]);

  // Reset charImgError whenever activeCharacterId changes
  useEffect(() => {
    setCharImgError(false);
  }, [activeCharacterId]);

  // Reset A-Roll media error states when segment media URL changes
  useEffect(() => {
    setARollImgError(false);
  }, [activePreviewUrl]);

  useEffect(() => {
    setVideoLoadError(false);
  }, [activeSegment?.videoUrl, activeSegment?.id]);

  // Clamp timecode if timeline shrinks
  useEffect(() => {
    setTimecodeSeconds((prev) => (prev > totalDuration ? Math.max(0, totalDuration) : prev));
  }, [totalDuration]);

  // Preserve shot/scene anchor position across Scene <-> All Scenes scope switches
  useEffect(() => {
    const anchor = pendingScopeAnchorRef.current;
    if (!anchor || segments.length === 0) return;
    pendingScopeAnchorRef.current = null;
    const target =
      (anchor.shotId ? segments.find((s) => s.shotId === anchor.shotId) : null) ||
      segments.find((s) => s.sceneId === anchor.sceneId) ||
      segments[0];
    if (target) {
      const offset = Math.min(anchor.localOffset, Math.max(0, target.durationSeconds - 0.05));
      setTimecodeSeconds(target.startSeconds + Math.max(0, offset));
    }
  }, [segments, playbackScope]);

  // Handle external scene selection (e.g., dropdown in StudioPage header)
  useEffect(() => {
    if (activeSceneId === lastExternalSceneIdRef.current) return;
    lastExternalSceneIdRef.current = activeSceneId;
    if (!activeSceneId) return;

    if (playbackScope === "scene") {
      setTimecodeSeconds(0);
    } else {
      // If current timecode already sits inside activeSceneId, do not reset playhead
      if (activeSegment && activeSegment.sceneId === activeSceneId) {
        return;
      }
      const firstSeg = segments.find((s) => s.sceneId === activeSceneId);
      if (firstSeg) {
        setTimecodeSeconds(firstSeg.startSeconds);
      }
    }
  }, [activeSceneId, playbackScope, segments, activeSegment]);

  // Notify parent when active shot or scene changes from playback / scrubbing
  useEffect(() => {
    if (!activeSegment) return;
    const segKey = `${activeSegment.sceneId}:${activeSegment.shotId || ""}`;
    if (lastNotifiedSegmentKeyRef.current === segKey) return;
    lastNotifiedSegmentKeyRef.current = segKey;

    if (
      playbackScope === "all" &&
      activeSegment.sceneId &&
      activeSegment.sceneId !== activeSceneId &&
      onSelectScene
    ) {
      lastExternalSceneIdRef.current = activeSegment.sceneId;
      onSelectScene(activeSegment.sceneId);
    }

    if (onActiveShotChange) {
      const nextShotId = activeSegment.shot?.id || null;
      if (nextShotId !== (activeShotId || null)) {
        onActiveShotChange(activeSegment.shot || null);
      }
    }
  }, [activeSegment, playbackScope, activeSceneId, activeShotId, onSelectScene, onActiveShotChange]);

  // Auto-sync Viewport B character when active scene/shot changes (allows manual B-Roll override)
  useEffect(() => {
    if (!activeSegment || !onSelectCharacter || !characterList || characterList.length === 0) return;
    const segKey = `${activeSegment.sceneId}:${activeSegment.shotId || ""}`;
    if (lastSyncedCharSegKeyRef.current === segKey) return;
    lastSyncedCharSegKeyRef.current = segKey;

    const matchedCharId = resolveMatchedCharacterId(activeSegment, characterList);
    if (matchedCharId && matchedCharId !== activeCharacterId) {
      onSelectCharacter(matchedCharId);
    }
  }, [activeSegment, characterList, activeCharacterId, onSelectCharacter]);

  // Playback loop aligned to actual cumulative duration & playbackSpeed
  useEffect(() => {
    if (!isPlaying) return;
    let lastTs = performance.now();
    const interval = setInterval(() => {
      const now = performance.now();
      const deltaSec = Math.min(0.25, Math.max(0.01, (now - lastTs) / 1000));
      lastTs = now;

      setTimecodeSeconds((prev) => {
        const next = prev + deltaSec * playbackSpeed;
        if (next >= totalDuration) {
          if (isLooping && totalDuration > 0) {
            return 0;
          }
          setIsPlaying(false);
          return totalDuration;
        }
        return next;
      });
    }, 50);

    return () => clearInterval(interval);
  }, [isPlaying, playbackSpeed, totalDuration, isLooping]);

  // Sync HTML5 <video> element playback state, rate, mute, and seek offset
  useEffect(() => {
    const vid = videoRef.current;
    if (!vid || !activeVideoUrl) return;
    vid.playbackRate = playbackSpeed;
    vid.muted = isMuted;
  }, [playbackSpeed, isMuted, activeVideoUrl]);

  useEffect(() => {
    const vid = videoRef.current;
    if (!vid || !activeVideoUrl) return;
    if (isPlaying) {
      const playPromise = vid.play();
      if (playPromise && typeof playPromise.catch === "function") {
        playPromise.catch(() => {
          if (!vid.muted) {
            vid.muted = true;
            vid.play().catch(() => {});
          }
        });
      }
    } else {
      vid.pause();
    }
  }, [isPlaying, activeVideoUrl, activeSegment?.id]);

  useEffect(() => {
    const vid = videoRef.current;
    if (!vid || !activeVideoUrl || !activeSegment) return;
    const localTime = Math.max(0, timecodeSeconds - activeSegment.startSeconds);
    const targetTime =
      Number.isFinite(vid.duration) && vid.duration > 0
        ? Math.min(localTime, Math.max(0, vid.duration - 0.05))
        : localTime;
    if (Math.abs(vid.currentTime - targetTime) > 0.35) {
      try {
        vid.currentTime = targetTime;
      } catch {
        // Ignore seek errors before media metadata is ready
      }
    }
  }, [timecodeSeconds, activeSegment, activeVideoUrl]);

  const togglePlayPause = useCallback(() => {
    setIsPlaying((prev) => {
      const next = !prev;
      if (next && timecodeSeconds >= totalDuration - 0.05) {
        setTimecodeSeconds(0);
      }
      setLastTransportKey(next ? "PLAY (K)" : "PAUSE (K)");
      return next;
    });
  }, [timecodeSeconds, totalDuration]);

  const jumpRelative = useCallback(
    (deltaSeconds: number, label: string) => {
      setTimecodeSeconds((prev) => Math.max(0, Math.min(totalDuration, prev + deltaSeconds)));
      setLastTransportKey(label);
    },
    [totalDuration]
  );

  const jumpToSegmentIndex = useCallback(
    (index: number) => {
      if (segments.length === 0) return;
      const clampedIdx = Math.max(0, Math.min(segments.length - 1, index));
      const target = segments[clampedIdx];
      if (!target) return;
      setTimecodeSeconds(target.startSeconds);
      setLastTransportKey(target.label.toUpperCase());
    },
    [segments]
  );

  const handleScopeToggle = useCallback(
    (nextScope: PlaybackScope) => {
      if (nextScope === playbackScope) return;
      if (activeSegment) {
        pendingScopeAnchorRef.current = {
          sceneId: activeSegment.sceneId,
          shotId: activeSegment.shotId,
          localOffset: Math.max(0, timecodeSeconds - activeSegment.startSeconds),
        };
        if (nextScope === "scene" && activeSegment.sceneId && activeSegment.sceneId !== activeSceneId) {
          lastExternalSceneIdRef.current = activeSegment.sceneId;
          onSelectScene?.(activeSegment.sceneId);
        }
      }
      setPlaybackScope(nextScope);
      onPlaybackScopeChange?.(nextScope);
      setLastTransportKey(nextScope === "all" ? "SCOPE: ALL SCENES" : "SCOPE: ACTIVE SCENE");
    },
    [playbackScope, activeSegment, timecodeSeconds, activeSceneId, onSelectScene, onPlaybackScopeChange]
  );

  // Keyboard Transport Controls (J = Rewind, K = Pause/Play, L = Fast Forward, Space = Toggle)
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      const isTextInput =
        (target.tagName === "INPUT" && (target as HTMLInputElement).type !== "range") ||
        target.tagName === "TEXTAREA" ||
        target.tagName === "SELECT" ||
        target.isContentEditable;
      if (isTextInput) return;

      const key = e.key.toLowerCase();
      if (key === "k" || e.code === "Space") {
        e.preventDefault();
        togglePlayPause();
      } else if (key === "j") {
        e.preventDefault();
        jumpRelative(-2.5, "REWIND -2.5s (J)");
      } else if (key === "l") {
        e.preventDefault();
        jumpRelative(2.5, "FAST-FORWARD +2.5s (L)");
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [togglePlayPause, jumpRelative]);

  // Clear key toast
  useEffect(() => {
    if (lastTransportKey) {
      const timer = setTimeout(() => setLastTransportKey(null), 1200);
      return () => clearTimeout(timer);
    }
  }, [lastTransportKey]);

  // Aspect ratio styling container class
  const getAspectContainerClass = (hasMedia: boolean) => {
    if (!hasMedia) {
      return "min-h-[280px] sm:min-h-[320px]";
    }
    switch (aspectRatio) {
      case "2.39:1":
        return "aspect-[2.39/1]";
      case "16:9":
        return "aspect-video";
      case "9:16":
        return "aspect-[9/16] max-h-[460px] mx-auto";
      default:
        return "aspect-video";
    }
  };

  const kenBurnsAnim = getKenBurnsAnimation(activeCameraCode, activeSegmentIndex);
  const kenBurnsDuration = Math.max(1.2, (activeSegment?.durationSeconds || 5.0) / playbackSpeed);
  const progressPct = Math.min(100, Math.max(0, (timecodeSeconds / safeTotalDuration) * 100));
  const hoveredSegment = hoveredSegmentId
    ? segments.find((s) => s.id === hoveredSegmentId) || null
    : null;

  return (
    <div className="flex flex-col bg-panel border border-border rounded-xl overflow-hidden shadow-studio">
      {/* Top Header Bar: Modes & Aspect Ratio Presets */}
      <div className="p-3 border-b border-border bg-elevated/40 flex flex-wrap items-center justify-between gap-3 text-xs">
        {/* Left: Viewport Mode Switcher */}
        <div className="flex items-center gap-1.5">
          <div className="flex items-center p-0.5 bg-canvas rounded-lg border border-border">
            <button
              type="button"
              onClick={() => setViewportMode("dual")}
              className={cn(
                "px-2.5 py-1 rounded-md font-medium text-[11px] transition-all flex items-center gap-1.5",
                viewportMode === "dual"
                  ? "bg-elevated text-amber-400 border border-amber-500/30 shadow-sm"
                  : "text-obsidian-muted hover:text-obsidian-primary"
              )}
            >
              <Columns className="w-3.5 h-3.5" />
              <span>Dual-Viewport</span>
            </button>
            <button
              type="button"
              onClick={() => setViewportMode("a_roll")}
              className={cn(
                "px-2.5 py-1 rounded-md font-medium text-[11px] transition-all flex items-center gap-1.5",
                viewportMode === "a_roll"
                  ? "bg-elevated text-amber-400 border border-amber-500/30 shadow-sm"
                  : "text-obsidian-muted hover:text-obsidian-primary"
              )}
            >
              <Eye className="w-3.5 h-3.5" />
              <span>A-Roll Only</span>
            </button>
            <button
              type="button"
              onClick={() => setViewportMode("b_roll")}
              className={cn(
                "px-2.5 py-1 rounded-md font-medium text-[11px] transition-all flex items-center gap-1.5",
                viewportMode === "b_roll"
                  ? "bg-elevated text-amber-400 border border-amber-500/30 shadow-sm"
                  : "text-obsidian-muted hover:text-obsidian-primary"
              )}
            >
              <Layers className="w-3.5 h-3.5" />
              <span>Reference Continuity</span>
            </button>
          </div>
        </div>

        {/* Center: Active Scene Slugline */}
        <div
          className="hidden md:flex items-center gap-2 font-mono text-[11px] text-obsidian-secondary truncate max-w-sm"
          data-testid="player-active-scene-title"
        >
          <span className="w-2 h-2 rounded-full bg-amber-500 shrink-0" />
          <span className="truncate">{headerSceneTitle}</span>
        </div>

        {/* Right: Aspect Ratio Presets */}
        <div className="flex items-center gap-1">
          <span className="text-[10px] font-mono text-obsidian-muted uppercase mr-1">Aspect:</span>
          {(["2.39:1", "16:9", "9:16"] as AspectRatioType[]).map((ratio) => (
            <button
              key={ratio}
              type="button"
              onClick={() => onChangeAspectRatio(ratio)}
              className={cn(
                "px-2 py-0.5 rounded text-[11px] font-mono font-semibold transition-all border",
                aspectRatio === ratio
                  ? "bg-amber-500/20 text-amber-400 border-amber-500/40 shadow-sm"
                  : "bg-canvas/60 text-obsidian-muted hover:text-obsidian-primary border-border"
              )}
            >
              {ratio}
            </button>
          ))}
        </div>
      </div>

      {/* Main Viewport Stage Area */}
      <div className="relative bg-canvas p-4 sm:p-6 flex items-center justify-center min-h-[380px] lg:min-h-[440px] overflow-hidden">
        {/* Keypress Transport HUD Overlay */}
        {lastTransportKey && (
          <div className="absolute top-4 left-1/2 -translate-x-1/2 z-30 px-3 py-1 rounded-full bg-elevated/90 border border-amber-500/50 text-amber-400 font-mono text-xs shadow-glow animate-in fade-in zoom-in duration-100">
            {lastTransportKey}
          </div>
        )}

        <div
          className={cn(
            "w-full transition-all duration-300",
            viewportMode === "dual"
              ? "grid grid-cols-1 lg:grid-cols-2 gap-4"
              : "flex justify-center"
          )}
        >
          {/* Viewport A: Hybrid Video & Animatic Player (A-Roll) */}
          {(viewportMode === "dual" || viewportMode === "a_roll") && (
            <div
              data-testid="viewport-a-roll"
              data-segment-id={activeSegment?.id || ""}
              className={cn(
                "relative rounded-lg overflow-hidden border border-border/80 bg-obsidian-canvas flex flex-col justify-between shadow-2xl group",
                viewportMode === "dual"
                  ? getAspectContainerClass(hasActiveVisual)
                  : cn(getAspectContainerClass(hasActiveVisual), "w-full max-w-[800px]")
              )}
            >
              {/* Layer 0: Ambient Background & Hybrid Media Canvas */}
              <div className="absolute inset-0 bg-gradient-to-tr from-black via-[#0B0F17] to-[#161D26] pointer-events-none z-0 overflow-hidden">
                <div className="absolute inset-0 opacity-[0.07] bg-[radial-gradient(#fff_1px,transparent_1px)] [background-size:16px_16px]" />

                {activeVideoUrl ? (
                  <video
                    ref={videoRef}
                    key={activeVideoUrl}
                    data-testid="a-roll-video"
                    src={activeVideoUrl}
                    muted={isMuted}
                    playsInline
                    preload="auto"
                    onLoadedMetadata={() => {
                      const vid = videoRef.current;
                      if (!vid || !activeSegment) return;
                      const localTime = Math.max(0, timecodeSeconds - activeSegment.startSeconds);
                      const target =
                        Number.isFinite(vid.duration) && vid.duration > 0
                          ? Math.min(localTime, Math.max(0, vid.duration - 0.05))
                          : localTime;
                      try {
                        vid.currentTime = target;
                        vid.playbackRate = playbackSpeed;
                      } catch {
                        // Ignore initial seek errors
                      }
                      if (isPlaying) {
                        vid.play().catch(() => {});
                      }
                    }}
                    onError={() => setVideoLoadError(true)}
                    className="w-full h-full object-cover pointer-events-auto"
                  />
                ) : (
                  activePreviewUrl &&
                  !aRollImgError && (
                    /* eslint-disable-next-line @next/next/no-img-element */
                    <img
                      key={activeSegment?.id || activePreviewUrl}
                      data-testid="a-roll-image"
                      src={activePreviewUrl}
                      alt={activeSegment ? `${activeSegment.label} A-Roll Keyframe` : "A-Roll Live Preview"}
                      onError={() => setARollImgError(true)}
                      style={
                        isMotionEnabled
                          ? {
                              animationName: kenBurnsAnim,
                              animationDuration: `${kenBurnsDuration}s`,
                              animationTimingFunction:
                                kenBurnsAnim === "kb-handheld" ? "ease-in-out" : "linear",
                              animationIterationCount: kenBurnsAnim === "kb-handheld" ? "infinite" : 1,
                              animationFillMode: "forwards",
                              animationPlayState: isPlaying ? "running" : "paused",
                              willChange: "transform",
                            }
                          : undefined
                      }
                      className="w-full h-full object-cover pointer-events-auto"
                    />
                  )
                )}

                {/* Animated Playback Progress Glow Bar */}
                {isPlaying && (
                  <div className="absolute bottom-0 left-0 right-0 h-1 bg-amber-500 animate-pulse shadow-glow z-10" />
                )}
              </div>

              {/* Layer 1: Normal Document Flow Container */}
              <div className="relative z-10 flex flex-col justify-between min-h-full flex-1 w-full">
                {/* Viewport A Header Bar */}
                {(() => {
                  const providerBadge = getProviderBadge(activeProvider);
                  return (
                    <div className="shrink-0 p-2 sm:p-2.5 flex items-center justify-between gap-1.5 bg-gradient-to-b from-black/80 to-transparent text-[10px] sm:text-[11px] font-mono">
                      <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                        <span className="px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-400 font-bold border border-amber-500/30 shrink-0">
                          {activeVideoUrl ? "A-ROLL // VIDEO" : "A-ROLL // ANIMATIC"}
                        </span>
                        {activeSegment && (
                          <span
                            data-testid="a-roll-shot-badge"
                            className="px-1.5 py-0.5 rounded bg-black/70 text-amber-300 border border-amber-500/30 text-[9px] sm:text-[10px] font-semibold shrink-0"
                          >
                            {activeSegment.label} &bull; {activeCameraCode}
                          </span>
                        )}
                        {providerBadge && (
                          <span
                            title="Provider asal gambar tersimpan (bukan status live worker/SOCKS5)"
                            className={cn(
                              "px-1.5 py-0.5 rounded border text-[9px] sm:text-[10px] font-bold shrink-0",
                              providerBadge.className
                            )}
                          >
                            {providerBadge.label}
                          </span>
                        )}
                        {hasActiveVisual && onGeneratePreview && (
                          <button
                            type="button"
                            onClick={() =>
                              onGeneratePreview({
                                sceneId: activeSegment?.sceneId ?? null,
                                shotId: activeSegment?.shotId ?? null,
                              })
                            }
                            disabled={isLoadingPreview}
                            aria-busy={isLoadingPreview}
                            className="px-1.5 py-0.5 rounded bg-slate-800/80 hover:bg-slate-700 text-amber-400 border border-border flex items-center gap-1 transition-colors text-[9px] sm:text-[10px] shrink-0 disabled:opacity-70 cursor-pointer"
                            title="Regenerate 360p Preview"
                          >
                            {isLoadingPreview ? (
                              <Loader2 className="w-2.5 h-2.5 animate-spin" />
                            ) : (
                              <Sparkles className="w-2.5 h-2.5" />
                            )}
                            <span>{isLoadingPreview ? "Generating…" : "Regen"}</span>
                          </button>
                        )}
                        {liveStatus && (
                          <div
                            className="flex items-center gap-1.5 shrink-0"
                            title={`Status live worker & proxy (terpisah dari badge asal gambar). Worker: ${liveStatus.workerStatus}. SOCKS5: ${liveStatus.socksDetail || ""}`}
                          >
                            <span
                              className={`flex items-center gap-1 rounded border px-1.5 py-0.5 text-[9px] sm:text-[10px] font-mono font-bold ${
                                liveStatus.workerHealthy
                                  ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                                  : "border-rose-500/40 bg-rose-500/15 text-rose-300"
                              }`}
                            >
                              <span className={`h-1.5 w-1.5 rounded-full ${liveStatus.workerHealthy ? "bg-emerald-400" : "bg-rose-400"}`} />
                              Worker {liveStatus.workerHealthy ? liveStatus.workerStatus.toUpperCase() : "OFFLINE"}
                            </span>
                            <span
                              className={`flex items-center gap-1 rounded border px-1.5 py-0.5 text-[9px] sm:text-[10px] font-mono font-bold ${
                                liveStatus.socksHealthy
                                  ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                                  : "border-rose-500/40 bg-rose-500/15 text-rose-300"
                              }`}
                            >
                              <span className={`h-1.5 w-1.5 rounded-full ${liveStatus.socksHealthy ? "bg-emerald-400" : "bg-rose-400"}`} />
                              SOCKS5 {liveStatus.socksHealthy ? "ONLINE" : "OFFLINE"}
                              {liveStatus.socksHealthy && liveStatus.socksLatencyMs != null
                                ? ` ${liveStatus.socksLatencyMs}ms`
                                : ""}
                            </span>
                          </div>
                        )}
                      </div>
                      <span className="px-1.5 py-0.5 rounded bg-black/60 text-obsidian-muted border border-border shrink-0 text-[9px] sm:text-[10px] flex items-center gap-1">
                        {activeVideoUrl && <Video className="w-2.5 h-2.5 text-emerald-400" />}
                        <span>{activeVideoUrl ? "VIDEO STREAM" : "360p ANIMATIC"} &bull; {aspectRatio}</span>
                      </span>
                    </div>
                  );
                })()}

                {/* Center Interactive Stage */}
                {hasActiveVisual && isLoadingPreview ? (
                  <div className="flex-1 flex flex-col items-center justify-center p-4 my-auto bg-black/65 backdrop-blur-[2px] rounded-lg mx-2 text-center space-y-2 z-20">
                    <div className="w-9 h-9 border-2 border-amber-500 border-t-transparent rounded-full animate-spin mx-auto shadow-glow" />
                    <div className="font-mono text-xs text-amber-400 font-bold uppercase tracking-wider">
                      {previewProgress?.label || "Regenerating 360p Preview..."}
                    </div>
                    <div className="font-mono text-[10px] text-obsidian-muted">
                      {previewProgress
                        ? `${aspectRatio} • ${previewProgress.elapsedSec}s${previewProgress.jobId ? ` • job ${previewProgress.jobId.slice(0, 8)}…` : ""}`
                        : `Polya AI Preview Engine • ${aspectRatio}`}
                    </div>
                  </div>
                ) : !hasActiveVisual ? (
                  <div className="flex-1 flex flex-col items-center justify-center p-3 sm:p-4 my-auto text-center space-y-2.5">
                    {isLoadingPreview ? (
                      <div className="space-y-2">
                        <div className="w-10 h-10 border-2 border-amber-500 border-t-transparent rounded-full animate-spin mx-auto shadow-glow" />
                        <div className="font-mono text-xs text-amber-400 font-bold uppercase tracking-wider">
                          {previewProgress?.label || "Rendering 360p Preview..."}
                        </div>
                        <div className="font-mono text-[10px] text-obsidian-muted">
                          {previewProgress
                            ? `${aspectRatio} • ${previewProgress.elapsedSec}s${previewProgress.jobId ? ` • job ${previewProgress.jobId.slice(0, 8)}…` : ""}`
                            : `Polya AI Preview Engine • ${aspectRatio}`}
                        </div>
                      </div>
                    ) : (
                      <>
                        <div className="w-12 h-12 rounded-xl bg-panel/80 border border-amber-500/30 flex items-center justify-center text-amber-400 shadow-glow">
                          <Film className="w-6 h-6 animate-pulse" />
                        </div>
                        <div>
                          <div className="font-cinzel text-xs sm:text-sm uppercase font-bold tracking-widest text-obsidian-primary">
                            A-Roll Primary Generation
                          </div>
                          <div className="font-mono text-[10px] sm:text-[11px] text-obsidian-muted flex items-center justify-center gap-2 mt-0.5">
                            <span>{styleCode}</span>
                            <span>&bull;</span>
                            <span>{activeCameraCode}</span>
                            <span>&bull;</span>
                            <span>{activeLightingCode}</span>
                          </div>
                        </div>

                        {previewNotice && (
                          <div className="px-3 py-1 rounded bg-amber-500/15 border border-amber-500/30 text-amber-300 font-mono text-[10px] max-w-xs">
                            {previewNotice}
                          </div>
                        )}
                        {previewError && (
                          <div className="px-3 py-1 rounded bg-rose-500/15 border border-rose-500/30 text-rose-300 font-mono text-[10px] max-w-xs">
                            {previewError}
                          </div>
                        )}

                        {onGeneratePreview && (
                          <button
                            type="button"
                            onClick={() =>
                              onGeneratePreview({
                                sceneId: activeSegment?.sceneId ?? activeSceneId ?? null,
                                shotId: activeSegment?.shotId ?? null,
                              })
                            }
                            disabled={isLoadingPreview}
                            aria-busy={isLoadingPreview}
                            className="mt-1 px-4 py-2 min-h-[38px] rounded-lg bg-amber-500 hover:bg-amber-400 text-slate-950 font-mono font-bold text-xs flex items-center gap-1.5 shadow-glow transition-all active:scale-95 disabled:opacity-70 cursor-pointer"
                          >
                            {isLoadingPreview ? (
                              <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            ) : (
                              <Sparkles className="w-3.5 h-3.5" />
                            )}
                            <span>{isLoadingPreview ? "Generating…" : "Generate 360p Preview"}</span>
                          </button>
                        )}
                      </>
                    )}
                  </div>
                ) : (
                  <div className="flex-1 flex flex-col justify-end pb-1">
                    {previewNotice && (
                      <div className="mx-3 mb-2 px-3 py-2 rounded-md border border-amber-500/50 bg-amber-950/85 text-left text-[11px] font-medium text-amber-200 shadow-lg">
                        {previewNotice}
                      </div>
                    )}
                    {previewError && (
                      <div
                        role="alert"
                        className="mx-3 mb-2 px-3 py-2 rounded-md border border-rose-500/50 bg-rose-950/85 text-left text-[11px] font-medium text-rose-200 shadow-lg"
                      >
                        {previewError}
                      </div>
                    )}
                    {showSubtitles && activeDialogue && (
                      <div
                        data-testid="a-roll-subtitle-overlay"
                        className="mx-3 mb-1 px-3 py-1.5 rounded-lg bg-black/80 border border-amber-500/25 backdrop-blur-sm text-center shadow-lg"
                      >
                        <p className="text-[11px] sm:text-xs font-sans text-slate-100 leading-snug line-clamp-2">
                          {activeDialogue}
                        </p>
                      </div>
                    )}
                  </div>
                )}

                {/* Bottom Footer Bar */}
                <div className="shrink-0 p-2 sm:p-2.5 flex items-center justify-between bg-gradient-to-t from-black/90 to-transparent text-[11px] font-mono text-obsidian-secondary">
                  <div className="flex items-center gap-2">
                    <span
                      className={cn(
                        "w-2 h-2 rounded-full",
                        isPlaying ? "bg-emerald-400 animate-ping" : "bg-amber-400/70"
                      )}
                    />
                    <span className="text-obsidian-primary font-bold">
                      {formatTimecode(timecodeSeconds)}
                    </span>
                  </div>
                  <span>FRAME {activeFrame.toString().padStart(5, "0")}</span>
                </div>
              </div>
            </div>
          )}

          {/* Viewport B: Reference Continuity Master (B-Roll / DNA Anchor) */}
          {(viewportMode === "dual" || viewportMode === "b_roll") && (() => {
            const activeChar =
              characterList?.find((c) => c.id === activeCharacterId) ||
              characterList?.[0] ||
              null;
            const rawCharImageUrl =
              activeChar?.front_image_url ||
              activeChar?.closeup_image_url ||
              activeChar?.three_quarter_image_url ||
              activeChar?.side_image_url ||
              null;
            const charImageUrl = resolveMediaUrl(rawCharImageUrl);
            const hasCharMedia = Boolean(charImageUrl && !charImgError);

            return (
              <div
                data-testid="viewport-b-roll"
                className={cn(
                  "relative rounded-lg overflow-hidden border border-border/80 bg-obsidian-canvas flex flex-col justify-between shadow-2xl group",
                  viewportMode === "dual"
                    ? getAspectContainerClass(hasCharMedia)
                    : cn(getAspectContainerClass(hasCharMedia), "w-full max-w-[800px]")
                )}
              >
                {/* Layer 0: Ambient Background & Character Media */}
                <div className="absolute inset-0 bg-gradient-to-tl from-black via-[#13171F] to-[#1E2530] pointer-events-none z-0 overflow-hidden">
                  <div className="absolute inset-0 opacity-[0.05] bg-[radial-gradient(#38bdf8_1px,transparent_1px)] [background-size:16px_16px]" />

                  {hasCharMedia && (
                    <div className="relative w-full h-full">
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img
                        src={charImageUrl!}
                        alt={activeChar?.name || "Character Continuity Anchor"}
                        onError={() => setCharImgError(true)}
                        className="w-full h-full object-cover object-top pointer-events-auto"
                      />
                      <div className="absolute inset-0 bg-gradient-to-t from-black/80 via-transparent to-black/30 pointer-events-none z-10" />
                      <div className="absolute inset-0 border border-blue-500/20 pointer-events-none z-10" />
                    </div>
                  )}
                </div>

                {/* Layer 1: Normal Document Flow Container */}
                <div className="relative z-10 flex flex-col justify-between min-h-full flex-1 w-full">
                  {/* Viewport B Header Bar */}
                  <div className="shrink-0 p-2 sm:p-2.5 flex items-center justify-between gap-1.5 bg-gradient-to-b from-black/80 to-transparent text-[10px] sm:text-[11px] font-mono">
                    <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                      <span className="px-1.5 py-0.5 rounded bg-blue-500/20 text-blue-400 font-bold border border-blue-500/30 shrink-0">
                        B-ROLL<span className="hidden sm:inline">{" // DNA MASTER LOCK"}</span>
                      </span>
                      {characterList && characterList.length > 1 && onSelectCharacter && (
                        <select
                          aria-label="Select Continuity Character"
                          value={activeChar?.id || ""}
                          onChange={(e) => {
                            setCharImgError(false);
                            onSelectCharacter(e.target.value);
                          }}
                          className="px-1.5 py-0.5 rounded bg-black/80 text-blue-300 border border-blue-500/40 text-[9px] sm:text-[10px] font-mono focus:outline-none focus:ring-1 focus:ring-blue-400 max-w-[110px] sm:max-w-[140px] truncate cursor-pointer"
                          title="Switch Active Continuity Anchor"
                        >
                          {characterList.map((c) => (
                            <option key={c.id} value={c.id} className="bg-slate-900 text-white">
                              {c.name}
                            </option>
                          ))}
                        </select>
                      )}
                      {characterList && characterList.length === 1 && activeChar && (
                        <span className="px-1.5 py-0.5 rounded bg-blue-500/10 text-blue-300 border border-blue-500/20 text-[9px] sm:text-[10px] truncate max-w-[100px]">
                          {activeChar.name}
                        </span>
                      )}
                    </div>
                    {(() => {
                      if (!activeChar) {
                        return (
                          <span className="px-1.5 py-0.5 rounded bg-black/60 text-obsidian-muted border border-border shrink-0 text-[9px] sm:text-[10px]">
                            NO ANCHOR
                          </span>
                        );
                      }
                      const resolvedStatus =
                        qcStatus || (hasCharMedia && activePreviewUrl ? "READY" : "PENDING");
                      const scoreSuffix = typeof qcScore === "number" ? ` ${Math.round(qcScore)}%` : "";
                      const badgeCls =
                        resolvedStatus === "PASS" || resolvedStatus === "READY"
                          ? "text-emerald-400 border-emerald-500/30"
                          : resolvedStatus === "FAIL"
                          ? "text-rose-400 border-rose-500/30"
                          : "text-amber-400 border-amber-500/30";
                      return (
                        <span
                          className={cn(
                            "px-1.5 py-0.5 rounded bg-black/60 border shrink-0 text-[9px] sm:text-[10px] font-bold",
                            badgeCls
                          )}
                        >
                          QC {resolvedStatus}
                          {scoreSuffix}
                        </span>
                      );
                    })()}
                  </div>

                  {/* Center Interactive Stage or Caption */}
                  {hasCharMedia ? (
                    <div className="flex-1 flex flex-col justify-end px-3 pb-1">
                      <div className="space-y-0.5">
                        <div className="font-cinzel text-xs font-bold text-white tracking-wider flex items-center gap-1.5">
                          <span className="w-1.5 h-1.5 rounded-full bg-blue-400 animate-pulse" />
                          <span>{activeChar?.name}</span>
                        </div>
                        <div className="font-mono text-[9px] text-blue-300/80">
                          DNA SEED #{activeChar?.dna_seed || "LOCKED"} &bull; {activeChar?.role || "LEAD"}
                        </div>
                      </div>
                    </div>
                  ) : activeChar ? (
                    <div className="flex-1 flex flex-col items-center justify-center p-3 sm:p-4 my-auto text-center space-y-2.5 max-w-xs mx-auto">
                      <div className="w-12 h-12 rounded-xl bg-panel/80 border border-blue-500/30 flex items-center justify-center mx-auto text-blue-400 shadow-sm">
                        <Camera className="w-6 h-6" />
                      </div>
                      <div className="space-y-1">
                        <div className="font-cinzel text-xs sm:text-sm uppercase font-bold tracking-wider text-obsidian-primary">
                          {activeChar.name}
                        </div>
                        <div className="font-mono text-[10px] sm:text-[11px] text-obsidian-muted">
                          Role: {activeChar.role} &bull; DNA Seed #{activeChar.dna_seed || "Pending"}
                        </div>
                      </div>
                      {projectId && (
                        <Link
                          href={`/projects/${projectId}/bible#characters`}
                          className="inline-flex items-center gap-1 px-3 py-1.5 min-h-[36px] rounded-lg bg-blue-500/20 hover:bg-blue-500/30 border border-blue-500/40 text-blue-300 font-mono text-[11px] font-semibold transition-colors cursor-pointer"
                        >
                          <span>Upload Character Sheet</span>
                        </Link>
                      )}
                    </div>
                  ) : (
                    <div className="flex-1 flex flex-col items-center justify-center p-3 sm:p-4 my-auto text-center space-y-2.5 max-w-xs mx-auto">
                      <div className="w-12 h-12 rounded-xl bg-panel/80 border border-border flex items-center justify-center mx-auto text-obsidian-muted shadow-sm">
                        <Layers className="w-6 h-6" />
                      </div>
                      <div className="space-y-1">
                        <div className="font-cinzel text-xs sm:text-sm uppercase font-bold tracking-wider text-obsidian-primary">
                          No Character Anchor
                        </div>
                        <p className="font-mono text-[10px] sm:text-[11px] text-obsidian-muted">
                          Lock visual continuity across shots with biometric facial DNA.
                        </p>
                      </div>
                      {projectId && (
                        <Link
                          href={`/projects/${projectId}/bible#characters`}
                          className="inline-flex items-center gap-1.5 px-4 py-2 min-h-[38px] rounded-lg bg-blue-600 hover:bg-blue-500 text-white font-mono text-xs font-semibold shadow-md transition-all active:scale-95 cursor-pointer"
                        >
                          <Sparkles className="w-3.5 h-3.5" />
                          <span>Configure DNA Lock</span>
                        </Link>
                      )}
                    </div>
                  )}

                  {/* Viewport B Footer Bar */}
                  <div className="shrink-0 p-2 sm:p-2.5 flex items-center justify-between gap-1 bg-gradient-to-t from-black/90 to-transparent text-[10px] sm:text-[11px] font-mono text-obsidian-secondary">
                    <span className="text-obsidian-muted truncate">
                      {activeChar ? "INSIGHTFACE BIOMETRIC REF" : "CONTINUITY DISABLED"}
                    </span>
                    <span className="text-blue-400 font-semibold shrink-0">
                      {activeChar ? "IMMUTABLE ANCHOR" : "UNLOCKED"}
                    </span>
                  </div>
                </div>
              </div>
            );
          })()}
        </div>
      </div>

      {/* =========================================================================
       * Playhead Scrubbing Bar (NLE Timecode Slider + Shot/Scene Segment Markers)
       * Visually & functionally distinct from the 12-Step Pipeline Scrubber below.
       * ========================================================================= */}
      <div
        data-testid="playhead-scrubber-bar"
        className="px-3 py-2.5 bg-canvas/95 border-t border-border space-y-2 text-xs"
      >
        {/* Top Row: Scope Toggle, Active Shot Info, Motion/Subtitle Toggles & Duration */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            {/* Playback Scope Toggle: Scene vs All Scenes */}
            <div
              className="flex items-center p-0.5 bg-panel rounded-lg border border-border"
              role="group"
              aria-label="Playback Scope"
            >
              <button
                type="button"
                data-testid="scope-scene-btn"
                onClick={() => handleScopeToggle("scene")}
                className={cn(
                  "px-2 py-0.5 rounded text-[10px] font-mono font-semibold transition-all",
                  playbackScope === "scene"
                    ? "bg-amber-500/20 text-amber-400 border border-amber-500/40"
                    : "text-obsidian-muted hover:text-obsidian-primary"
                )}
              >
                Scene
              </button>
              <button
                type="button"
                data-testid="scope-all-btn"
                onClick={() => handleScopeToggle("all")}
                className={cn(
                  "px-2 py-0.5 rounded text-[10px] font-mono font-semibold transition-all",
                  playbackScope === "all"
                    ? "bg-amber-500/20 text-amber-400 border border-amber-500/40"
                    : "text-obsidian-muted hover:text-obsidian-primary"
                )}
              >
                All Scenes
              </button>
            </div>

            {/* Active Segment Info */}
            {activeSegment && (
              <span className="font-mono text-[10px] text-obsidian-secondary truncate max-w-[220px] sm:max-w-xs">
                <span className="text-amber-400 font-semibold">{activeSegment.label}</span>
                <span className="text-obsidian-muted">
                  {" "}
                  ({activeSegmentIndex + 1}/{segments.length} &bull; {activeSegment.durationSeconds.toFixed(1)}s)
                </span>
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {/* Ken Burns Motion Toggle */}
            <button
              type="button"
              data-testid="toggle-motion-btn"
              onClick={() => setIsMotionEnabled((prev) => !prev)}
              title="Toggle Ken Burns Camera Motion (Animatic)"
              className={cn(
                "px-2 py-0.5 rounded border text-[10px] font-mono font-semibold flex items-center gap-1 transition-colors",
                isMotionEnabled
                  ? "bg-amber-500/15 text-amber-300 border-amber-500/40"
                  : "bg-panel text-obsidian-muted border-border hover:text-obsidian-primary"
              )}
            >
              <Move className="w-3 h-3" />
              <span>Motion</span>
            </button>

            {/* Subtitle / Dialogue Overlay Toggle */}
            <button
              type="button"
              data-testid="toggle-subtitles-btn"
              onClick={() => setShowSubtitles((prev) => !prev)}
              title="Toggle Subtitle / Dialogue Overlay"
              className={cn(
                "px-2 py-0.5 rounded border text-[10px] font-mono font-semibold flex items-center gap-1 transition-colors",
                showSubtitles
                  ? "bg-blue-500/15 text-blue-300 border-blue-500/40"
                  : "bg-panel text-obsidian-muted border-border hover:text-obsidian-primary"
              )}
            >
              <Captions className="w-3 h-3" />
              <span>Subtitles</span>
            </button>

            {/* Cumulative Timecode / Total Duration */}
            <span
              data-testid="scrubber-duration-readout"
              className="font-mono text-[10px] text-obsidian-muted pl-1"
            >
              {formatTimecode(timecodeSeconds)} / {formatTimecode(totalDuration)}
            </span>
          </div>
        </div>

        {/* Segment Markers & Hover Tooltip */}
        <div className="relative pt-1">
          {hoveredSegment && (
            <div className="absolute -top-7 left-1/2 -translate-x-1/2 z-20 px-2.5 py-0.5 rounded bg-elevated border border-amber-500/40 text-[10px] font-mono text-amber-300 whitespace-nowrap shadow-studio pointer-events-none">
              {hoveredSegment.label} &bull; {hoveredSegment.cameraCode} &bull;{" "}
              {hoveredSegment.durationSeconds.toFixed(1)}s
              {hoveredSegment.videoUrl ? " • VIDEO" : ""}
            </div>
          )}

          {/* Proportional Segment Boundary Track */}
          <div className="relative h-5 rounded-md bg-panel border border-border overflow-hidden flex items-stretch">
            {segments.map((seg, idx) => {
              const isSegActive = idx === activeSegmentIndex;
              const isNewScene = idx > 0 && segments[idx - 1].sceneId !== seg.sceneId;
              return (
                <button
                  key={seg.id}
                  type="button"
                  data-testid={`scrubber-segment-${idx}`}
                  onClick={() => jumpToSegmentIndex(idx)}
                  onMouseEnter={() => setHoveredSegmentId(seg.id)}
                  onMouseLeave={() => setHoveredSegmentId(null)}
                  title={`${seg.label} (${seg.cameraCode}) — ${seg.durationSeconds.toFixed(1)}s`}
                  style={{ flexGrow: seg.durationSeconds, flexBasis: 0 }}
                  className={cn(
                    "relative h-full min-w-[6px] flex items-center justify-center px-1 text-[9px] font-mono transition-colors overflow-hidden focus:outline-none cursor-pointer",
                    idx < segments.length - 1 &&
                      (isNewScene ? "border-r-2 border-amber-500/50" : "border-r border-border/80"),
                    isSegActive
                      ? "bg-amber-500/25 text-amber-300 font-bold"
                      : seg.endSeconds <= timecodeSeconds
                      ? "bg-amber-500/10 text-obsidian-secondary hover:bg-amber-500/20"
                      : "bg-transparent text-obsidian-muted hover:bg-elevated/80 hover:text-obsidian-primary"
                  )}
                >
                  {segments.length <= 14 && (
                    <span className="truncate">
                      {seg.shotNumber ? `SH${seg.shotNumber}` : `S${seg.sceneNumber}`}
                    </span>
                  )}
                </button>
              );
            })}

            {/* Playhead Needle across Segment Track */}
            <div
              className="absolute top-0 bottom-0 w-0.5 bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.9)] pointer-events-none z-10"
              style={{ left: `${progressPct}%` }}
            />
          </div>

          {/* Continuous Scrubbing Range Slider */}
          <div className="relative mt-1.5 flex items-center">
            <div className="w-full h-1.5 rounded-full bg-panel border border-border overflow-hidden pointer-events-none">
              <div
                className="h-full bg-gradient-to-r from-amber-600 to-amber-400"
                style={{ width: `${progressPct}%` }}
              />
            </div>
            <input
              type="range"
              data-testid="playhead-scrubber-input"
              aria-label="Playhead Scrubber"
              min={0}
              max={safeTotalDuration}
              step={1 / 24}
              value={Math.min(timecodeSeconds, safeTotalDuration)}
              onChange={(e) => {
                const nextTime = parseFloat(e.target.value);
                if (Number.isFinite(nextTime)) {
                  setTimecodeSeconds(Math.max(0, Math.min(totalDuration, nextTime)));
                }
              }}
              className="absolute inset-0 w-full h-4 opacity-0 cursor-pointer z-10"
            />
            <div
              className="absolute w-3 h-3 -ml-1.5 rounded-full bg-amber-400 border-2 border-canvas shadow-[0_0_8px_rgba(245,158,11,0.8)] pointer-events-none"
              style={{ left: `${progressPct}%` }}
            />
          </div>
        </div>
      </div>

      {/* =========================================================================
       * Interactive Transport Controls & Keyboard Shortcuts Bar
       * ========================================================================= */}
      <div className="p-3 bg-panel border-t border-border flex flex-wrap items-center justify-between gap-3 text-xs">
        {/* Left: Transport Buttons (Prev Shot / J / K / L / Next Shot / Reset) */}
        <div className="flex flex-wrap items-center gap-1.5 sm:gap-2">
          {/* Prev Shot */}
          <button
            type="button"
            data-testid="transport-prev-shot"
            title="Previous Shot / Scene"
            disabled={activeSegmentIndex <= 0}
            onClick={() => jumpToSegmentIndex(activeSegmentIndex - 1)}
            className="p-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <SkipBack className="w-3.5 h-3.5" />
          </button>

          {/* Rewind (J) */}
          <button
            type="button"
            data-testid="transport-rewind"
            title="Rewind 2.5s (Hotkey: J)"
            onClick={() => jumpRelative(-2.5, "REWIND -2.5s (J)")}
            className="p-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors"
          >
            <Rewind className="w-4 h-4" />
          </button>

          {/* Play / Pause Toggle (K or Space) */}
          <button
            type="button"
            data-testid="transport-play-pause"
            title="Play / Pause (Hotkey: K or Space)"
            onClick={togglePlayPause}
            className="px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold flex items-center gap-2 transition-all shadow-glow"
          >
            {isPlaying ? <Pause className="w-4 h-4 fill-current" /> : <Play className="w-4 h-4 fill-current" />}
            <span className="font-mono text-xs">{isPlaying ? "PAUSE" : "PLAY"}</span>
          </button>

          {/* Fast Forward (L) */}
          <button
            type="button"
            data-testid="transport-fast-forward"
            title="Fast Forward 2.5s (Hotkey: L)"
            onClick={() => jumpRelative(2.5, "FAST-FORWARD +2.5s (L)")}
            className="p-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors"
          >
            <FastForward className="w-4 h-4" />
          </button>

          {/* Next Shot */}
          <button
            type="button"
            data-testid="transport-next-shot"
            title="Next Shot / Scene"
            disabled={activeSegmentIndex >= segments.length - 1}
            onClick={() => jumpToSegmentIndex(activeSegmentIndex + 1)}
            className="p-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <SkipForward className="w-3.5 h-3.5" />
          </button>

          {/* Reset Frame */}
          <button
            type="button"
            data-testid="transport-reset"
            title="Reset to Beginning"
            onClick={() => {
              setTimecodeSeconds(0);
              setIsPlaying(false);
              setLastTransportKey("RESET 00:00:00:00");
            }}
            className="p-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors"
          >
            <RotateCcw className="w-3.5 h-3.5" />
          </button>
        </div>

        {/* Center: Timecode & Transport Hotkey Tooltip */}
        <div className="flex items-center gap-3 font-mono">
          <div
            data-testid="transport-timecode"
            className="px-3 py-1 rounded bg-canvas border border-border text-amber-400 font-bold tracking-wider text-xs"
          >
            {formatTimecode(timecodeSeconds)}
          </div>
          <div className="hidden xl:flex items-center gap-1.5 text-[10px] text-obsidian-muted">
            <span className="px-1 py-0.5 rounded bg-canvas border border-border text-obsidian-secondary">J</span>
            <span>Rewind</span>
            <span className="px-1 py-0.5 rounded bg-canvas border border-border text-obsidian-secondary ml-1">K</span>
            <span>Pause/Play</span>
            <span className="px-1 py-0.5 rounded bg-canvas border border-border text-obsidian-secondary ml-1">L</span>
            <span>Forward</span>
          </div>
        </div>

        {/* Right: Playback Speed, Loop & Audio Controls */}
        <div className="flex items-center gap-2">
          {/* Speed Presets */}
          <div className="flex items-center p-0.5 bg-canvas rounded-lg border border-border text-[10px] font-mono">
            {[0.5, 1.0, 2.0].map((spd) => (
              <button
                key={spd}
                type="button"
                onClick={() => setPlaybackSpeed(spd)}
                className={cn(
                  "px-2 py-0.5 rounded font-semibold transition-colors",
                  playbackSpeed === spd
                    ? "bg-elevated text-amber-400 border border-amber-500/30"
                    : "text-obsidian-muted hover:text-obsidian-primary"
                )}
              >
                {spd}x
              </button>
            ))}
          </div>

          {/* Loop Toggle */}
          <button
            type="button"
            data-testid="transport-loop-toggle"
            onClick={() => setIsLooping((prev) => !prev)}
            className={cn(
              "p-2 rounded-lg border transition-colors",
              isLooping
                ? "bg-amber-500/15 border-amber-500/40 text-amber-400"
                : "bg-canvas hover:bg-elevated border-border text-obsidian-secondary hover:text-obsidian-primary"
            )}
            title={isLooping ? "Loop Playback: ON" : "Loop Playback: OFF"}
          >
            <Repeat className="w-3.5 h-3.5" />
          </button>

          {/* Audio Mute Toggle */}
          <button
            type="button"
            data-testid="transport-mute-toggle"
            onClick={() => setIsMuted(!isMuted)}
            className="p-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors"
            title={isMuted ? "Unmute" : "Mute"}
          >
            {isMuted ? <VolumeX className="w-3.5 h-3.5 text-rose-400" /> : <Volume2 className="w-3.5 h-3.5" />}
          </button>
        </div>
      </div>
    </div>
  );
}
