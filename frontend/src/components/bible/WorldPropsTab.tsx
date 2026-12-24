"use client";

import React, { useState } from "react";
import {
  Package,
  MapPin,
  Sparkles,
  Loader2,
  AlertCircle,
  AlertTriangle,
  Compass,
  Lock,
  Clapperboard,
  Users,
  Film,
  Edit3,
  Check,
  X,
  ChevronDown,
  ChevronUp,
  FileText,
} from "lucide-react";
import {
  api,
  EnvironmentItem,
  ExtrasItem,
  PropItem,
  GenerationMeta,
  WorldPropVariation,
} from "@/lib/api";

interface WorldPropsTabProps {
  worldRules: Record<string, any>;
  isLocked?: boolean;
  onSave?: (rules: Record<string, any>) => Promise<void> | void;
  project?: any;
  characters?: any[];
  projectId?: string;
  onRefresh?: () => Promise<void> | void;
}

export default function WorldPropsTab({
  worldRules,
  isLocked = false,
  onSave,
  project,
  characters = [],
  projectId,
  onRefresh,
}: WorldPropsTabProps) {
  const [isGenerating, setIsGenerating] = useState(false);
  const [isCreatingRevision, setIsCreatingRevision] = useState(false);
  const [isSavingEdit, setIsSavingEdit] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [additionalNotes, setAdditionalNotes] = useState<string>("");
  const [showNotesInput, setShowNotesInput] = useState<boolean>(false);

  // Inline edit state for Environments
  const [editingEnvIdx, setEditingEnvIdx] = useState<number | null>(null);
  const [envDraft, setEnvDraft] = useState<EnvironmentItem | null>(null);

  // Inline edit state for Hero Props
  const [editingPropIdx, setEditingPropIdx] = useState<number | null>(null);
  const [propDraft, setPropDraft] = useState<PropItem | null>(null);

  // Multi-option AI variation state
  const [variationTarget, setVariationTarget] = useState<{
    itemType: "environment" | "prop";
    item: EnvironmentItem | PropItem;
  } | null>(null);
  const [variations, setVariations] = useState<WorldPropVariation[]>([]);
  const [isLoadingVariations, setIsLoadingVariations] = useState<boolean>(false);
  const [variationError, setVariationError] = useState<string | null>(null);
  const [applyingVariationId, setApplyingVariationId] = useState<string | null>(null);

  const environments: EnvironmentItem[] = Array.isArray(worldRules?.environments)
    ? worldRules.environments
    : [];
  const propsList: PropItem[] = Array.isArray(worldRules?.props) ? worldRules.props : [];
  const extrasList: ExtrasItem[] = Array.isArray(worldRules?.extras) ? worldRules.extras : [];
  const generationMeta: GenerationMeta | undefined = worldRules?.generation_meta;

  const EXTRAS_CODES = [
    "#Extras 01",
    "#Extras 02",
    "#Extras 03",
    "#Extras 04",
    "#Extras 05",
    "#Extras 06",
    "#Extras 07",
    "#Extras 08",
  ];
  const [editingExtrasCode, setEditingExtrasCode] = useState<string | null>(null);
  const [extrasDraft, setExtrasDraft] = useState<ExtrasItem | null>(null);

  const handleSaveExtrasItem = async () => {
    if (!projectId || !extrasDraft || isLocked || isSavingEdit) return;
    try {
      setIsSavingEdit(true);
      setErrorMsg(null);
      const nextExtras = [
        ...extrasList.filter((item) => item.code !== extrasDraft.code),
        extrasDraft,
      ].sort((a, b) => a.code.localeCompare(b.code));
      const nextRules = { ...(worldRules || {}), extras: nextExtras };
      if (onSave) {
        await onSave(nextRules);
      } else {
        await api.bible.update(projectId, { world_rules: nextRules });
      }
      setEditingExtrasCode(null);
      setExtrasDraft(null);
      if (onRefresh) await onRefresh();
    } catch (err: any) {
      setErrorMsg(err?.message || "Failed to save Extras 01-08 record.");
    } finally {
      setIsSavingEdit(false);
    }
  };

  const hasData = environments.length > 0 || propsList.length > 0;

  const charsCount =
    characters.length ||
    generationMeta?.context_ingested?.characters_count ||
    0;
  const scenesCount =
    project?.stats?.scenes_count ||
    generationMeta?.context_ingested?.scenes_count ||
    0;
  const styleCode =
    project?.target_style_code ||
    generationMeta?.context_ingested?.style_code ||
    "#Style 01";

  const handleGenerate = async () => {
    if (!projectId || isLocked || isGenerating) return;

    try {
      setIsGenerating(true);
      setErrorMsg(null);
      await api.bible.generateWorldProps(projectId, {
        additional_notes: additionalNotes.trim() || undefined,
      });
      if (onRefresh) {
        await onRefresh();
      }
    } catch (err: any) {
      setErrorMsg(
        err?.message || "Failed to generate world environments and hero props via Polya AI Director."
      );
    } finally {
      setIsGenerating(false);
    }
  };

  const handleCreateNewRevision = async () => {
    if (!projectId || isCreatingRevision) return;

    try {
      setIsCreatingRevision(true);
      setErrorMsg(null);
      await api.bible.newRevision(projectId, {
        reason: "Showrunner requested editable revision from frozen DNA (ADR-0004).",
      });
      if (onRefresh) {
        await onRefresh();
      }
    } catch (err: any) {
      setErrorMsg(
        err?.message ||
          "Failed to create a new MPB revision. The frozen revision was not modified."
      );
    } finally {
      setIsCreatingRevision(false);
    }
  };

  const persistWorldRulesPatch = async (patch: Record<string, any>) => {
    const nextRules = { ...worldRules, ...patch };
    setIsSavingEdit(true);
    setErrorMsg(null);
    try {
      if (projectId) {
        await api.bible.update(projectId, { world_rules: nextRules });
        if (onRefresh) await onRefresh();
      } else if (onSave) {
        await onSave(nextRules);
      }
    } catch (err: any) {
      setErrorMsg(err?.message || "Failed to save World & Props edit.");
    } finally {
      setIsSavingEdit(false);
    }
  };

  const handleSaveEnv = async (idx: number) => {
    if (!envDraft) return;
    const nextEnvs = environments.map((e, i) => (i === idx ? envDraft : e));
    await persistWorldRulesPatch({ environments: nextEnvs });
    setEditingEnvIdx(null);
    setEnvDraft(null);
  };

  const handleSaveProp = async (idx: number) => {
    if (!propDraft) return;
    const nextProps = propsList.map((p, i) => (i === idx ? propDraft : p));
    await persistWorldRulesPatch({ props: nextProps });
    setEditingPropIdx(null);
    setPropDraft(null);
  };

  const openVariations = async (
    itemType: "environment" | "prop",
    item: EnvironmentItem | PropItem
  ) => {
    if (!projectId || isLocked) return;
    setVariationTarget({ itemType, item: { ...item } });
    setVariations([]);
    setVariationError(null);
    setIsLoadingVariations(true);
    try {
      const res = await api.bible.generateWorldPropVariations(projectId, {
        item_type: itemType,
        code: item.code,
        current_item: item as unknown as Record<string, any>,
        additional_notes: additionalNotes.trim() || undefined,
      });
      setVariations(res.data || []);
    } catch (err: any) {
      setVariationError(err?.message || "Failed to generate variations.");
    } finally {
      setIsLoadingVariations(false);
    }
  };

  const closeVariations = () => {
    setVariationTarget(null);
    setVariations([]);
    setVariationError(null);
    setApplyingVariationId(null);
  };

  const handleApplyVariation = async (variation: WorldPropVariation) => {
    if (!variationTarget) return;
    setApplyingVariationId(variation.variation_id);
    const target = variationTarget.item;
    if (variationTarget.itemType === "environment") {
      const original = target as EnvironmentItem;
      const next: EnvironmentItem = {
        ...original,
        name: variation.name || original.name,
        lighting_code: variation.lighting_code || original.lighting_code,
        architecture: variation.visual_description || original.architecture,
        atmosphere: variation.rationale || original.atmosphere,
        lighting_and_audio: variation.ambient_foley || original.lighting_and_audio,
      };
      const idx = environments.findIndex((e) => e.code === original.code);
      const nextEnvs = environments.map((e, i) => (i === idx ? next : e));
      await persistWorldRulesPatch({ environments: nextEnvs });
    } else {
      const original = target as PropItem;
      const next: PropItem = {
        ...original,
        name: variation.name || original.name,
        material_and_wear: variation.visual_details || original.material_and_wear,
        narrative_utility: variation.dramatic_significance || original.narrative_utility,
      };
      const idx = propsList.findIndex((p) => p.code === original.code);
      const nextProps = propsList.map((p, i) => (i === idx ? next : p));
      await persistWorldRulesPatch({ props: nextProps });
    }
    closeVariations();
  };

  return (
    <div className="space-y-6 font-sans">
      {/* Header Bar */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 p-4 rounded-xl bg-panel border border-border">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-cinzel text-sm sm:text-base font-bold uppercase tracking-wider text-obsidian-primary flex items-center gap-2">
              <Compass className="w-4 h-4 text-amber-500 shrink-0" />
              <span>Polya AI Director — World &amp; Props Engine</span>
            </h3>

            {hasData && (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[10px] font-mono bg-panel border border-amber-500/30 text-amber-400 font-semibold shadow-sm">
                <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse shrink-0" />
                <span>
                  {environments.length} Envs &bull; {propsList.length} Props
                </span>
              </span>
            )}

            {generationMeta && (
              generationMeta.engine === "polya_ai_director_llm" ? (
                <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-mono bg-emerald-500/10 border border-emerald-500/30 text-emerald-400 font-semibold shadow-sm">
                  <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 shrink-0" />
                  <span>Polya AI Director &bull; Live LLM ({generationMeta.model || "geminis"})</span>
                </span>
              ) : (
                <span
                  className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-mono bg-amber-500/10 border border-amber-500/30 text-amber-400 font-semibold shadow-sm"
                  title={generationMeta.fallback_reason || "Contextual procedural synthesis"}
                >
                  <AlertTriangle className="w-3 h-3 text-amber-400 shrink-0" />
                  <span>Procedural Fallback</span>
                </span>
              )
            )}
          </div>

          <p className="text-xs font-mono text-obsidian-muted mt-1">
            Hollywood Production Design standard: 5 Key Environments (#Env 01–05) and 5 Signature Hero Props (#Prop 01–05) anchored to visual DNA &amp; cast continuity.
          </p>
        </div>

        {/* Action Controls */}
        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {!isLocked && (
            <button
              type="button"
              onClick={() => setShowNotesInput((v) => !v)}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 font-mono text-xs transition-colors"
            >
              {showNotesInput ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
              <span>Director Notes</span>
            </button>
          )}
          {isLocked ? (
            <>
              <span className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-panel border border-border text-obsidian-muted font-mono text-xs">
                <Lock className="w-3.5 h-3.5 text-amber-500/70" />
                <span>DNA Frozen</span>
              </span>
              {projectId && onRefresh && (
                <button
                  type="button"
                  disabled={isCreatingRevision}
                  onClick={handleCreateNewRevision}
                  className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg bg-emerald-500 hover:bg-emerald-600 disabled:opacity-50 text-canvas font-mono font-bold text-xs transition-colors shadow-sm shrink-0"
                  title="Spawn version+1 as an unlocked draft; the frozen revision stays immutable (ADR-0004)"
                >
                  {isCreatingRevision ? (
                    <>
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      <span>Spawning revision…</span>
                    </>
                  ) : (
                    <>
                      <FileText className="w-3.5 h-3.5" />
                      <span>Create New Revision</span>
                    </>
                  )}
                </button>
              )}
            </>
          ) : (
            hasData && projectId && (
              <button
                type="button"
                onClick={handleGenerate}
                disabled={isGenerating}
                className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 disabled:opacity-50 text-canvas font-mono font-bold text-xs transition-colors shadow-sm shrink-0"
                title="Re-generate all 5 environments and 5 hero props using Polya AI Director"
              >
                {isGenerating ? (
                  <>
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    <span>Synthesizing...</span>
                  </>
                ) : (
                  <>
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>✨ Re-generate via Polya AI Director</span>
                  </>
                )}
              </button>
            )
          )}
        </div>
      </div>

      {/* Collapsible Director & Narrative Notes (additional_notes) */}
      {(showNotesInput || !hasData) && !isLocked && (
        <div className="p-3.5 rounded-xl bg-panel border border-amber-500/30 space-y-2 font-mono text-xs">
          <label className="text-[10px] text-amber-400 font-bold uppercase tracking-wider block">
            Director &amp; Narrative Notes (Optional Steering for World &amp; Props)
          </label>
          <textarea
            value={additionalNotes}
            onChange={(e) => setAdditionalNotes(e.target.value)}
            rows={2}
            placeholder="e.g. Emphasize flooded colonial canal locks, brass oil lanterns, salt-corroded iron catwalks, and wet acoustic echoes..."
            className="w-full px-3 py-2 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs focus:border-amber-500 focus:outline-none resize-none"
          />
        </div>
      )}

      {/* Context Linked Strip */}
      <div className="p-3 rounded-xl bg-canvas border border-border flex flex-wrap items-center justify-between gap-2.5 font-mono text-xs">
        <div className="flex flex-wrap items-center gap-2 sm:gap-3">
          <span className="text-[10px] text-obsidian-muted uppercase font-bold tracking-wider">
            Context Linked:
          </span>
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-panel border border-border text-amber-400 font-semibold text-[11px]">
            <Clapperboard className="w-3 h-3 text-amber-500 shrink-0" />
            <span>Style: {styleCode}</span>
          </span>
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-panel border border-border text-obsidian-secondary text-[11px]">
            <Users className="w-3 h-3 text-cyan-400 shrink-0" />
            <span>{charsCount} Cast Characters</span>
          </span>
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-panel border border-border text-obsidian-secondary text-[11px]">
            <Film className="w-3 h-3 text-purple-400 shrink-0" />
            <span>{scenesCount > 0 ? `${scenesCount} Storyboard Scenes` : "50-Scene Arc Blueprint"}</span>
          </span>
        </div>

        {generationMeta?.generated_at && (
          <span className="text-[10px] text-obsidian-muted">
            Updated: {new Date(generationMeta.generated_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
          </span>
        )}
      </div>

      {errorMsg && (
        <div className="p-3.5 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-400 text-xs flex items-center gap-2 font-mono">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span className="break-words">{errorMsg}</span>
        </div>
      )}

      {/* Interactive Empty State */}
      {!hasData && (
        <div className="p-6 sm:p-8 rounded-2xl bg-panel border border-dashed border-amber-500/30 text-center space-y-6">
          <div className="max-w-xl mx-auto space-y-4">
            <div className="w-12 h-12 rounded-2xl bg-amber-500/10 border border-amber-500/30 flex items-center justify-center text-amber-500 mx-auto">
              <Compass className="w-6 h-6 animate-pulse" />
            </div>

            <div className="space-y-1.5">
              <h4 className="font-cinzel text-base sm:text-lg font-bold text-obsidian-primary">
                No World Environments or Hero Props Synthesized
              </h4>
              <p className="text-xs font-mono text-obsidian-muted leading-relaxed">
                Stage 6 of the Hollywood 16-Stage Pipeline requires at least 1 key environment and signature hero prop to establish narrative and tactile continuity.
              </p>
            </div>

            {project && (
              <div className="p-4 rounded-xl bg-canvas border border-border text-left font-mono text-xs space-y-2">
                <div className="flex items-center justify-between border-b border-border/80 pb-1.5">
                  <span className="text-[10px] text-obsidian-muted uppercase">Active Production Context</span>
                  <span className="text-amber-400 font-bold truncate ml-2">{project.title}</span>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px] pt-1">
                  <div>
                    <span className="text-obsidian-muted">Genre/Tone: </span>
                    <span className="text-obsidian-secondary">{project.genre || project.settings?.genre || "Cinematic"}</span>
                  </div>
                  <div>
                    <span className="text-obsidian-muted">Style Code: </span>
                    <span className="text-obsidian-secondary">{styleCode}</span>
                  </div>
                </div>
                {project.synopsis && (
                  <p className="text-[11px] text-obsidian-secondary italic line-clamp-2 pt-1 border-t border-border/40">
                    &ldquo;{project.synopsis}&rdquo;
                  </p>
                )}
              </div>
            )}

            <div>
              <button
                type="button"
                onClick={handleGenerate}
                disabled={isGenerating || isLocked || !projectId}
                className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-amber-500 hover:bg-amber-600 disabled:opacity-50 text-canvas font-mono font-bold text-xs sm:text-sm transition-all shadow-glow hover:scale-[1.02] active:scale-[0.98]"
              >
                {isGenerating ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin" />
                    <span>Polya AI Director Synthesizing 5 Envs &amp; 5 Props...</span>
                  </>
                ) : (
                  <>
                    <Sparkles className="w-4 h-4" />
                    <span>✨ Generate World &amp; Props (Polya AI Director)</span>
                  </>
                )}
              </button>
              {isLocked && projectId && onRefresh && (
                <div className="mt-3 flex flex-col items-center gap-1.5">
                  <button
                    type="button"
                    onClick={handleCreateNewRevision}
                    disabled={isCreatingRevision}
                    className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-emerald-500 hover:bg-emerald-600 disabled:opacity-50 text-canvas font-mono font-bold text-xs sm:text-sm transition-all shadow-glow hover:scale-[1.02] active:scale-[0.98]"
                    title="Spawn version+1 as an unlocked draft; the frozen revision stays immutable (ADR-0004)"
                  >
                    {isCreatingRevision ? (
                      <>
                        <Loader2 className="w-4 h-4 animate-spin" />
                        <span>Spawning revision…</span>
                      </>
                    ) : (
                      <>
                        <FileText className="w-4 h-4" />
                        <span>Create New Revision</span>
                      </>
                    )}
                  </button>
                  <p className="text-[10px] font-mono text-obsidian-muted mt-1">
                    Master Production Bible is locked (DNA Frozen). Spawn an unlocked draft revision to generate — the frozen revision stays immutable.
                  </p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Environments Section (#Env 01 - 05) */}
      {environments.length > 0 && (
        <div className="p-4 rounded-xl bg-panel border border-border space-y-4">
          <div className="flex items-center justify-between">
            <label className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary flex items-center gap-1.5">
              <MapPin className="w-4 h-4 text-amber-500" />
              <span>Key Environments (#Env 01 - #Env 05)</span>
            </label>
            <span className="text-[10px] font-mono text-obsidian-muted">
              {environments.length} Core Narrative Locations
            </span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {environments.map((env, idx) => {
              const isEditing = editingEnvIdx === idx && envDraft;
              return (
                <div
                  key={env.code || `env_${idx}`}
                  className="p-3.5 rounded-xl bg-canvas border border-border hover:border-amber-500/40 transition-all space-y-2.5 font-mono text-xs"
                >
                  {isEditing ? (
                    <div className="space-y-2">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-bold text-amber-400">{env.code}</span>
                        <input
                          type="text"
                          value={envDraft.lighting_code || ""}
                          onChange={(e) => setEnvDraft({ ...envDraft, lighting_code: e.target.value })}
                          placeholder="#Light 01"
                          className="w-24 px-2 py-0.5 rounded bg-panel border border-border text-blue-400 text-[10px]"
                        />
                      </div>
                      <input
                        type="text"
                        value={envDraft.name}
                        onChange={(e) => setEnvDraft({ ...envDraft, name: e.target.value })}
                        placeholder="Environment Name"
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-primary font-sans font-bold text-xs"
                      />
                      <textarea
                        value={envDraft.architecture}
                        onChange={(e) => setEnvDraft({ ...envDraft, architecture: e.target.value })}
                        rows={2}
                        placeholder="Visual Architecture & Layout..."
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-secondary font-sans text-[11px]"
                      />
                      <textarea
                        value={envDraft.atmosphere}
                        onChange={(e) => setEnvDraft({ ...envDraft, atmosphere: e.target.value })}
                        rows={2}
                        placeholder="Atmosphere & Mood..."
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-secondary font-sans text-[11px]"
                      />
                      <input
                        type="text"
                        value={envDraft.lighting_and_audio || ""}
                        onChange={(e) => setEnvDraft({ ...envDraft, lighting_and_audio: e.target.value })}
                        placeholder="Lighting & Ambient Foley..."
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-muted font-sans text-[11px]"
                      />
                      <div className="flex justify-end gap-1.5 pt-1">
                        <button
                          type="button"
                          onClick={() => { setEditingEnvIdx(null); setEnvDraft(null); }}
                          className="px-2 py-1 rounded bg-panel border border-border text-obsidian-muted flex items-center gap-1"
                        >
                          <X className="w-3 h-3" />
                          <span>Cancel</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => handleSaveEnv(idx)}
                          disabled={isSavingEdit}
                          className="px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold flex items-center gap-1 disabled:opacity-50"
                        >
                          {isSavingEdit ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}
                          <span>Save</span>
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="flex items-start justify-between border-b border-border/80 pb-2 gap-2">
                        <div className="flex items-center gap-1.5 shrink-0">
                          <span className="font-bold text-amber-400">{env.code}</span>
                          {env.lighting_code && (
                            <span className="text-[9px] px-1.5 py-0.5 rounded bg-blue-500/10 border border-blue-500/20 text-blue-400 font-bold">
                              {env.lighting_code}
                            </span>
                          )}
                        </div>
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="text-[11px] font-bold text-obsidian-primary font-sans break-words text-right">
                            {env.name}
                          </span>
                          {!isLocked && (
                            <>
                              <button
                                type="button"
                                onClick={() => openVariations("environment", env)}
                                className="p-1 rounded text-obsidian-muted hover:text-amber-400 shrink-0"
                                title="Generate 3 AI Variations"
                              >
                                <Sparkles className="w-3 h-3" />
                              </button>
                              <button
                                type="button"
                                onClick={() => { setEditingEnvIdx(idx); setEnvDraft({ ...env }); }}
                                className="p-1 rounded text-obsidian-muted hover:text-amber-400 shrink-0"
                                title="Edit Environment"
                              >
                                <Edit3 className="w-3 h-3" />
                              </button>
                            </>
                          )}
                        </div>
                      </div>

                      {env.linked_scenes && (
                        <div className="text-[10px] text-amber-500/90 bg-amber-500/5 px-2 py-1 rounded border border-amber-500/10">
                          <span className="font-semibold uppercase text-[9px] text-obsidian-muted block">Linked Scenes:</span>
                          <span className="font-sans leading-tight">{env.linked_scenes}</span>
                        </div>
                      )}

                      <div className="space-y-1">
                        <span className="text-[10px] text-obsidian-muted uppercase">Architecture:</span>
                        <p className="text-[11px] text-obsidian-secondary leading-relaxed font-sans break-words">
                          {env.architecture}
                        </p>
                      </div>

                      <div className="space-y-1">
                        <span className="text-[10px] text-amber-500 uppercase">Atmosphere:</span>
                        <p className="text-[11px] text-obsidian-secondary leading-relaxed font-sans break-words">
                          {env.atmosphere}
                        </p>
                      </div>

                      <div className="space-y-1">
                        <span className="text-[10px] text-blue-400 uppercase">Lighting &amp; Audio:</span>
                        <p className="text-[10px] text-obsidian-muted leading-relaxed font-sans break-words">
                          {env.lighting_and_audio || (env.lighting && env.audio ? `${env.lighting} • ${env.audio}` : env.lighting || env.audio || "Standard setup")}
                        </p>
                      </div>
                    </>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Signature Props Section (#Prop 01 - 05) */}
      {propsList.length > 0 && (
        <div className="p-4 rounded-xl bg-panel border border-border space-y-4">
          <div className="flex items-center justify-between">
            <label className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary flex items-center gap-1.5">
              <Package className="w-4 h-4 text-amber-500" />
              <span>Signature Hero Props (#Prop 01 - #Prop 05)</span>
            </label>
            <span className="text-[10px] font-mono text-obsidian-muted">
              {propsList.length} Tactile Materiality Items
            </span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {propsList.map((prp, idx) => {
              const isEditing = editingPropIdx === idx && propDraft;
              return (
                <div
                  key={prp.code || `prop_${idx}`}
                  className="p-3.5 rounded-xl bg-canvas border border-border hover:border-amber-500/40 transition-all space-y-2.5 font-mono text-xs"
                >
                  {isEditing ? (
                    <div className="space-y-2">
                      <div className="text-amber-400 font-bold">{prp.code}</div>
                      <input
                        type="text"
                        value={propDraft.name}
                        onChange={(e) => setPropDraft({ ...propDraft, name: e.target.value })}
                        placeholder="Prop Name"
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-primary font-sans font-bold text-xs"
                      />
                      <input
                        type="text"
                        value={propDraft.owner_character || ""}
                        onChange={(e) => setPropDraft({ ...propDraft, owner_character: e.target.value })}
                        placeholder="Owner Character"
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-cyan-300 font-sans text-[11px]"
                      />
                      <textarea
                        value={propDraft.material_and_wear || propDraft.material || ""}
                        onChange={(e) => setPropDraft({ ...propDraft, material_and_wear: e.target.value })}
                        rows={2}
                        placeholder="Visual Details, Materiality & Wear..."
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-secondary font-sans text-[11px]"
                      />
                      <textarea
                        value={propDraft.narrative_utility || propDraft.weight || ""}
                        onChange={(e) => setPropDraft({ ...propDraft, narrative_utility: e.target.value })}
                        rows={2}
                        placeholder="Dramatic Significance & Narrative Utility..."
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-secondary font-sans text-[11px]"
                      />
                      <input
                        type="text"
                        value={propDraft.action || ""}
                        onChange={(e) => setPropDraft({ ...propDraft, action: e.target.value })}
                        placeholder="Tactile Interaction..."
                        className="w-full px-2.5 py-1 rounded bg-panel border border-border text-obsidian-muted font-sans text-[11px]"
                      />
                      <div className="flex justify-end gap-1.5 pt-1">
                        <button
                          type="button"
                          onClick={() => { setEditingPropIdx(null); setPropDraft(null); }}
                          className="px-2 py-1 rounded bg-panel border border-border text-obsidian-muted flex items-center gap-1"
                        >
                          <X className="w-3 h-3" />
                          <span>Cancel</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => handleSaveProp(idx)}
                          disabled={isSavingEdit}
                          className="px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold flex items-center gap-1 disabled:opacity-50"
                        >
                          {isSavingEdit ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}
                          <span>Save</span>
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="flex items-start justify-between border-b border-border/80 pb-2 gap-2">
                        <span className="font-bold text-amber-400 shrink-0">{prp.code}</span>
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="text-[11px] font-bold text-obsidian-primary font-sans break-words text-right">
                            {prp.name}
                          </span>
                          {!isLocked && (
                            <>
                              <button
                                type="button"
                                onClick={() => openVariations("prop", prp)}
                                className="p-1 rounded text-obsidian-muted hover:text-amber-400 shrink-0"
                                title="Generate 3 AI Variations"
                              >
                                <Sparkles className="w-3 h-3" />
                              </button>
                              <button
                                type="button"
                                onClick={() => { setEditingPropIdx(idx); setPropDraft({ ...prp }); }}
                                className="p-1 rounded text-obsidian-muted hover:text-amber-400 shrink-0"
                                title="Edit Prop"
                              >
                                <Edit3 className="w-3 h-3" />
                              </button>
                            </>
                          )}
                        </div>
                      </div>

                      {prp.owner_character && (
                        <div className="text-[10px] text-cyan-400/90 bg-cyan-500/5 px-2 py-1 rounded border border-cyan-500/10 flex items-center gap-1.5">
                          <span className="text-[9px] uppercase text-obsidian-muted font-bold">Owner:</span>
                          <span className="font-sans font-semibold text-cyan-300 truncate">{prp.owner_character}</span>
                        </div>
                      )}

                      <div className="space-y-1">
                        <span className="text-[10px] text-obsidian-muted uppercase">Materiality &amp; Wear:</span>
                        <p className="text-[11px] text-obsidian-secondary leading-relaxed font-sans break-words">
                          {prp.material_and_wear || prp.material}
                        </p>
                      </div>

                      <div className="space-y-1">
                        <span className="text-[10px] text-emerald-400 uppercase">Narrative Utility:</span>
                        <p className="text-[11px] text-obsidian-secondary leading-relaxed font-sans break-words">
                          {prp.narrative_utility || prp.weight}
                        </p>
                      </div>

                      <div className="space-y-1">
                        <span className="text-[10px] text-amber-500 uppercase">Tactile Interaction:</span>
                        <p className="text-[10px] text-obsidian-muted leading-relaxed font-sans break-words">
                          {prp.action}
                        </p>
                      </div>
                    </>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Step 5: Extras & Crowd Sheets (#Extras 01 - #Extras 08) */}
      <div className="space-y-3 pt-2 border-t border-border/60">
        <div className="flex items-center justify-between gap-2">
          <h4 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary flex items-center gap-2">
            <Users className="w-3.5 h-3.5 text-amber-500" />
            <span>Step 5: Extras &amp; Crowd Sheets (#Extras 01 – #Extras 08)</span>
          </h4>
          <span className="text-[10px] font-mono text-obsidian-muted">
            {extrasList.length} / 8 persisted
          </span>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {EXTRAS_CODES.map((code) => {
            const existing = extrasList.find((e) => e.code === code);
            const isEditing = editingExtrasCode === code && extrasDraft;
            return (
              <div
                key={code}
                className="p-3 rounded-xl bg-canvas border border-border space-y-2 font-mono text-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] font-bold text-amber-400">{code}</span>
                  {!isLocked && !isEditing && (
                    <button
                      type="button"
                      onClick={() => {
                        setEditingExtrasCode(code);
                        setExtrasDraft(
                          existing
                            ? { ...existing }
                            : {
                                code,
                                label: "",
                                crowd_size: "",
                                cultural_context: "",
                                spatial_placement: "",
                                linked_scenes: "",
                                notes: "",
                              }
                        );
                      }}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-border text-[10px] text-obsidian-secondary hover:text-obsidian-primary"
                    >
                      <Edit3 className="w-3 h-3" />
                      <span>{existing ? "Edit" : "Define"}</span>
                    </button>
                  )}
                </div>
                {isEditing && extrasDraft ? (
                  <div className="space-y-1.5">
                    <input
                      type="text"
                      value={extrasDraft.label || ""}
                      onChange={(e) => setExtrasDraft({ ...extrasDraft, label: e.target.value })}
                      placeholder="Ensemble label"
                      className="w-full px-2 py-1 rounded bg-panel border border-border text-xs text-obsidian-primary"
                    />
                    <input
                      type="text"
                      value={extrasDraft.crowd_size || ""}
                      onChange={(e) => setExtrasDraft({ ...extrasDraft, crowd_size: e.target.value })}
                      placeholder="Crowd size (e.g. 12-person market cluster)"
                      className="w-full px-2 py-1 rounded bg-panel border border-border text-xs text-obsidian-primary"
                    />
                    <input
                      type="text"
                      value={extrasDraft.cultural_context || ""}
                      onChange={(e) =>
                        setExtrasDraft({ ...extrasDraft, cultural_context: e.target.value })
                      }
                      placeholder="Cultural & period context"
                      className="w-full px-2 py-1 rounded bg-panel border border-border text-xs text-obsidian-primary"
                    />
                    <input
                      type="text"
                      value={extrasDraft.spatial_placement || ""}
                      onChange={(e) =>
                        setExtrasDraft({ ...extrasDraft, spatial_placement: e.target.value })
                      }
                      placeholder="Spatial placement"
                      className="w-full px-2 py-1 rounded bg-panel border border-border text-xs text-obsidian-primary"
                    />
                    <div className="flex items-center gap-2 pt-1">
                      <button
                        type="button"
                        onClick={handleSaveExtrasItem}
                        disabled={isSavingEdit}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-amber-500 text-canvas font-bold text-[10px]"
                      >
                        <Check className="w-3 h-3" />
                        <span>Save</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setEditingExtrasCode(null);
                          setExtrasDraft(null);
                        }}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-border text-[10px] text-obsidian-muted"
                      >
                        <X className="w-3 h-3" />
                        <span>Cancel</span>
                      </button>
                    </div>
                  </div>
                ) : existing ? (
                  <div className="space-y-1 text-[11px] text-obsidian-secondary font-sans">
                    {existing.label && (
                      <div className="font-semibold text-obsidian-primary">{existing.label}</div>
                    )}
                    {existing.crowd_size && <div>Size: {existing.crowd_size}</div>}
                    {existing.cultural_context && <div>Context: {existing.cultural_context}</div>}
                    {existing.spatial_placement && (
                      <div>Placement: {existing.spatial_placement}</div>
                    )}
                  </div>
                ) : (
                  <p className="text-[11px] text-obsidian-muted italic font-sans">
                    Not yet defined for this project.
                  </p>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {/* Multi-Option AI Variations Modal */}
      {variationTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-5xl max-h-[90vh] overflow-y-auto rounded-xl bg-panel border border-border p-5 space-y-4 shadow-2xl">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 className="font-cinzel text-sm font-bold uppercase tracking-wider text-obsidian-primary flex items-center gap-2">
                  <Sparkles className="w-4 h-4 text-amber-500" />
                  <span>
                    3 AI Variations — {variationTarget.item.code}
                  </span>
                </h3>
                <p className="text-xs font-mono text-obsidian-muted mt-1">
                  {variationTarget.itemType === "environment" ? "Environment" : "Hero Prop"}:{" "}
                  {variationTarget.item.name}
                </p>
              </div>
              <button
                type="button"
                onClick={closeVariations}
                className="p-1.5 rounded-lg bg-canvas border border-border text-obsidian-muted hover:text-obsidian-primary"
                title="Close"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {isLoadingVariations && (
              <div className="flex items-center justify-center gap-2 py-10 text-xs font-mono text-obsidian-muted">
                <Loader2 className="w-4 h-4 animate-spin text-amber-500" />
                <span>Polya AI Director is drafting three distinct options...</span>
              </div>
            )}

            {variationError && (
              <div className="p-3 rounded-lg bg-canvas border border-rose-500/30 text-xs font-mono text-rose-400 flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{variationError}</span>
              </div>
            )}

            {!isLoadingVariations && !variationError && (
              <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
                {variations.map((variation) => (
                  <div
                    key={variation.variation_id}
                    className="flex flex-col p-3.5 rounded-xl bg-canvas border border-border hover:border-amber-500/40 transition-all space-y-2 font-mono text-xs"
                  >
                    <div className="flex items-center justify-between gap-2 border-b border-border/80 pb-2">
                      <span className="text-[10px] font-bold uppercase tracking-wide text-amber-400">
                        {variation.label}
                      </span>
                      {variationTypeBadge(variation, variationTarget.itemType)}
                    </div>
                    <div className="text-sm font-bold text-obsidian-primary font-sans">
                      {variation.name}
                    </div>
                    <p className="text-[11px] text-obsidian-secondary leading-relaxed font-sans">
                      {variation.rationale}
                    </p>
                    {variationTarget.itemType === "environment" ? (
                      <>
                        <VariationField label="Visual Description" value={variation.visual_description} tone="obsidian" />
                        <VariationField label="Lighting Code" value={variation.lighting_code} tone="blue" />
                        <VariationField label="Ambient Foley" value={variation.ambient_foley} tone="obsidian" />
                      </>
                    ) : (
                      <>
                        <VariationField label="Dramatic Significance" value={variation.dramatic_significance} tone="emerald" />
                        <VariationField label="Visual Details" value={variation.visual_details} tone="obsidian" />
                      </>
                    )}
                    <button
                      type="button"
                      onClick={() => handleApplyVariation(variation)}
                      disabled={applyingVariationId !== null}
                      className="mt-auto flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-[11px] transition-all disabled:opacity-50"
                    >
                      {applyingVariationId === variation.variation_id ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <Check className="w-3 h-3" />
                      )}
                      <span>Apply this option</span>
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function VariationField({
  label,
  value,
  tone,
}: {
  label: string;
  value?: string;
  tone: "obsidian" | "blue" | "emerald";
}) {
  if (!value) return null;
  const toneClass =
    tone === "blue" ? "text-blue-400" : tone === "emerald" ? "text-emerald-400" : "text-obsidian-muted";
  return (
    <div className="space-y-0.5">
      <span className={`text-[9px] uppercase font-bold ${toneClass}`}>{label}:</span>
      <p className="text-[10px] text-obsidian-secondary leading-relaxed font-sans">{value}</p>
    </div>
  );
}

function variationTypeBadge(variation: WorldPropVariation, itemType: "environment" | "prop") {
  const code = itemType === "environment" ? variation.lighting_code : variation.code;
  if (!code) return null;
  return (
    <span className="text-[9px] px-1.5 py-0.5 rounded bg-amber-500/10 border border-amber-500/20 text-amber-400 font-bold shrink-0">
      {code}
    </span>
  );
}
