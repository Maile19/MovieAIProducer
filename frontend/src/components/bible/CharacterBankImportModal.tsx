"use client";

import React, { useState, useEffect, useCallback } from "react";
import { createPortal } from "react-dom";
import {
  Users,
  Search,
  Sparkles,
  Check,
  Loader2,
  X,
  Palette,
  Layers,
  AlertCircle,
  CheckCircle2,
  Filter,
} from "lucide-react";
import { api, CharacterBankItem, Character } from "@/lib/api";
import { DEFAULT_STYLES, DEFAULT_CHARACTER_ROLES } from "@/lib/studio-constants";
import { cn } from "@/lib/utils";

interface CharacterBankImportModalProps {
  isOpen: boolean;
  onClose: () => void;
  projectId: string;
  activeStyleCode?: string | null;
  onImported: (importedChar: Character) => void | Promise<void>;
}

type StateImportMode = "dna_only" | "states_text_only" | "states_full";

export default function CharacterBankImportModal({
  isOpen,
  onClose,
  projectId,
  activeStyleCode,
  onImported,
}: CharacterBankImportModalProps) {
  const [mounted, setMounted] = useState(false);
  const [items, setItems] = useState<CharacterBankItem[]>([]);
  const [facets, setFacets] = useState<{
    styles: Array<{ code: string; name: string; count: number }>;
    genres: Array<{ value: string; count: number }>;
    roles: Array<{ value: string; count: number }>;
  }>({ styles: [], genres: [], roles: [] });
  const [isLoading, setIsLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [search, setSearch] = useState("");
  const [styleFilter, setStyleFilter] = useState<string>("all");
  const [genreFilter, setGenreFilter] = useState<string>("all");
  const [roleFilter, setRoleFilter] = useState<string>("all");
  const [matchActiveStyleOnly, setMatchActiveStyleOnly] = useState(false);

  const [selectedBankItem, setSelectedBankItem] = useState<CharacterBankItem | null>(null);
  // Stage 3: default now hydrates #State 01-05 definitions (states_text_only);
  // users can still downgrade to dna_only explicitly in the import options.
  const [stateImportMode, setStateImportMode] = useState<StateImportMode>("states_text_only");
  const [overrideName, setOverrideName] = useState("");
  const [overrideRole, setOverrideRole] = useState("");
  const [isImporting, setIsImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);

  useEffect(() => {
    setMounted(true);
  }, []);

  const normalizedActiveStyle = (activeStyleCode || "").trim();

  const fetchBank = useCallback(async () => {
    setIsLoading(true);
    setLoadError(null);
    try {
      const effectiveStyle = matchActiveStyleOnly && normalizedActiveStyle
        ? normalizedActiveStyle
        : styleFilter !== "all"
        ? styleFilter
        : undefined;

      const res = await api.characterBank.list({
        style_code: effectiveStyle,
        genre: genreFilter !== "all" ? genreFilter : undefined,
        role: roleFilter !== "all" ? roleFilter : undefined,
        search: search.trim() || undefined,
        preferred_style_code: normalizedActiveStyle || undefined,
        limit: 100,
        offset: 0,
      });
      setItems(res.data || []);
      setFacets(res.facets || { styles: [], genres: [], roles: [] });
      setSelectedBankItem((prev) => {
        if (prev && (res.data || []).some((x) => x.id === prev.id)) {
          return (res.data || []).find((x) => x.id === prev.id) || null;
        }
        return (res.data || [])[0] || null;
      });
    } catch (err: any) {
      setLoadError(err?.message || "Gagal memuat Bank Karakter.");
    } finally {
      setIsLoading(false);
    }
  }, [matchActiveStyleOnly, normalizedActiveStyle, styleFilter, genreFilter, roleFilter, search]);

  useEffect(() => {
    if (!isOpen) return;
    const timer = setTimeout(() => {
      fetchBank();
    }, 150);
    return () => clearTimeout(timer);
  }, [isOpen, fetchBank]);

  useEffect(() => {
    if (selectedBankItem) {
      setOverrideName(selectedBankItem.name);
      setOverrideRole(selectedBankItem.role);
      setImportError(null);
    }
  }, [selectedBankItem]);

  if (!isOpen || !mounted) return null;

  const handleImport = async () => {
    if (!selectedBankItem) return;
    setIsImporting(true);
    setImportError(null);
    const includeStates = stateImportMode !== "dna_only";
    const copyStateImages = stateImportMode === "states_full";
    const basePayload = {
      bank_character_id: selectedBankItem.id,
      include_states: includeStates,
      copy_state_images: copyStateImages,
      override_name: overrideName.trim() || undefined,
      override_role: overrideRole.trim() || undefined,
    };
    try {
      const res = await api.characterBank.importToProject(projectId, basePayload);
      await onImported(res.data);
      onClose();
    } catch (err: any) {
      // Stage 3 duplicate governance: exact/near duplicates need explicit
      // confirmation — never auto-merged. Ask once, then retry with flag.
      const code = (err as any)?.code;
      const dupFlag =
        code === "DUPLICATE_CHARACTER_NAME"
          ? "allow_duplicate_name"
          : code === "NEAR_DUPLICATE_CHARACTER"
            ? "confirm_near_duplicate"
            : null;
      if (dupFlag && window.confirm(`${err?.message || "Kemungkinan duplikat terdeteksi."}\n\nLanjutkan import sebagai karakter terpisah?`)) {
        try {
          const res = await api.characterBank.importToProject(projectId, {
            ...basePayload,
            [dupFlag]: true,
          });
          await onImported(res.data);
          onClose();
          return;
        } catch (retryErr: any) {
          setImportError(retryErr?.message || "Gagal meng-import karakter ke project.");
          return;
        }
      }
      setImportError(err?.message || "Gagal meng-import karakter ke project.");
    } finally {
      setIsImporting(false);
    }
  };

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5 bg-black/80 backdrop-blur-sm animate-in fade-in duration-200"
      onClick={() => {
        if (!isImporting) onClose();
      }}
    >
      <div
        className="w-full max-w-5xl max-h-[90vh] rounded-2xl bg-panel border border-border shadow-studio flex flex-col overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-5 py-4 border-b border-border bg-elevated/40 flex items-center justify-between gap-3 shrink-0">
          <div className="min-w-0">
            <h3 className="font-cinzel text-base sm:text-lg font-bold text-obsidian-primary flex items-center gap-2">
              <Users className="w-5 h-5 text-amber-500 shrink-0" />
              <span>Import dari Bank Karakter</span>
              {normalizedActiveStyle && (
                <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-amber-500/15 text-amber-400 border border-amber-500/40">
                  Prioritas: {normalizedActiveStyle}
                </span>
              )}
            </h3>
            <p className="text-[11px] font-mono text-obsidian-muted mt-0.5">
              Pilih karakter global siap pakai (DNA + Reference Cards ter-generate). Karakter dengan Style yang cocok diprioritaskan di atas.
            </p>
          </div>
          <button
            type="button"
            onClick={() => !isImporting && onClose()}
            className="p-1.5 rounded-lg text-obsidian-muted hover:text-obsidian-primary hover:bg-canvas transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Filters */}
        <div className="px-5 py-3 border-b border-border/70 bg-canvas/50 flex flex-wrap items-center gap-2.5 shrink-0">
          <div className="relative flex-1 min-w-[200px]">
            <Search className="w-3.5 h-3.5 text-obsidian-muted absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Cari nama, DNA, atau project asal..."
              className="w-full pl-8 pr-3 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary placeholder:text-obsidian-muted focus:outline-none focus:border-amber-500"
            />
          </div>

          {normalizedActiveStyle && (
            <button
              type="button"
              onClick={() => setMatchActiveStyleOnly((v) => !v)}
              className={cn(
                "px-2.5 py-1.5 rounded-lg border text-[11px] font-mono font-semibold flex items-center gap-1.5 transition-colors",
                matchActiveStyleOnly
                  ? "bg-amber-500/20 border-amber-500 text-amber-300"
                  : "bg-panel border-border text-obsidian-secondary hover:text-obsidian-primary"
              )}
            >
              <Palette className="w-3.5 h-3.5 text-amber-400" />
              <span>Hanya {normalizedActiveStyle}</span>
            </button>
          )}

          {!matchActiveStyleOnly && (
            <select
              value={styleFilter}
              onChange={(e) => setStyleFilter(e.target.value)}
              className="px-2.5 py-1.5 rounded-lg bg-panel border border-border text-[11px] font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
            >
              <option value="all">Semua #Style</option>
              {DEFAULT_STYLES.map((st) => (
                <option key={st.code} value={st.code}>
                  {st.code} - {st.name}
                </option>
              ))}
            </select>
          )}

          <select
            value={genreFilter}
            onChange={(e) => setGenreFilter(e.target.value)}
            className="px-2.5 py-1.5 rounded-lg bg-panel border border-border text-[11px] font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
          >
            <option value="all">Semua Genre</option>
            {facets.genres.map((g) => (
              <option key={g.value} value={g.value}>
                {g.value} ({g.count})
              </option>
            ))}
          </select>

          <select
            value={roleFilter}
            onChange={(e) => setRoleFilter(e.target.value)}
            className="px-2.5 py-1.5 rounded-lg bg-panel border border-border text-[11px] font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
          >
            <option value="all">Semua Role</option>
            {DEFAULT_CHARACTER_ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </div>

        {/* Body: 2-Column Picker + Config */}
        <div className="flex-1 overflow-hidden grid grid-cols-1 lg:grid-cols-12">
          {/* Left: Character Grid */}
          <div className="lg:col-span-7 overflow-y-auto p-4 border-b lg:border-b-0 lg:border-r border-border/70">
            {isLoading ? (
              <div className="flex flex-col items-center justify-center py-16 gap-2 text-obsidian-muted font-mono text-xs">
                <Loader2 className="w-6 h-6 text-amber-500 animate-spin" />
                <span>Memuat Bank Karakter...</span>
              </div>
            ) : loadError ? (
              <div className="p-4 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-300 text-xs font-mono flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{loadError}</span>
              </div>
            ) : items.length === 0 ? (
              <div className="py-14 text-center space-y-2 text-obsidian-muted font-mono text-xs">
                <Filter className="w-7 h-7 mx-auto opacity-50" />
                <p>Tidak ada karakter di Bank Karakter yang sesuai filter saat ini.</p>
              </div>
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                {items.map((item) => {
                  const isSelected = selectedBankItem?.id === item.id;
                  const isStyleMatch =
                    !!normalizedActiveStyle && item.style_code === normalizedActiveStyle;
                  const thumb =
                    item.primary_preview_url ||
                    item.closeup_image_url ||
                    item.front_image_url ||
                    "";

                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => setSelectedBankItem(item)}
                      className={cn(
                        "group text-left rounded-xl border overflow-hidden transition-all bg-canvas/80 flex gap-3 p-2.5",
                        isSelected
                          ? "border-amber-500 ring-1 ring-amber-500/50 bg-amber-500/5"
                          : "border-border hover:border-amber-500/40"
                      )}
                    >
                      <div className="w-20 h-20 rounded-lg bg-panel border border-border/80 overflow-hidden shrink-0 relative">
                        {thumb ? (
                          /* eslint-disable-next-line @next/next/no-img-element */
                          <img
                            src={thumb}
                            alt={item.name}
                            className="w-full h-full object-cover"
                          />
                        ) : (
                          <div className="w-full h-full flex items-center justify-center text-obsidian-muted">
                            <Users className="w-6 h-6 opacity-40" />
                          </div>
                        )}
                        {item.has_2k && (
                          <span className="absolute bottom-1 right-1 px-1 py-0.2 rounded bg-emerald-500/90 text-canvas font-mono text-[8px] font-bold">
                            2K
                          </span>
                        )}
                      </div>

                      <div className="min-w-0 flex-1 flex flex-col justify-between py-0.5">
                        <div>
                          <div className="flex items-center justify-between gap-1">
                            <span className="font-semibold text-xs text-obsidian-primary truncate">
                              {item.name}
                            </span>
                            {isSelected && (
                              <CheckCircle2 className="w-3.5 h-3.5 text-amber-400 shrink-0" />
                            )}
                          </div>
                          <div className="flex flex-wrap items-center gap-1 mt-1">
                            <span
                              className={cn(
                                "px-1.5 py-0.2 rounded text-[9px] font-mono border",
                                isStyleMatch
                                  ? "bg-amber-500/20 text-amber-300 border-amber-500/40 font-bold"
                                  : "bg-panel text-obsidian-secondary border-border"
                              )}
                            >
                              {item.style_code}
                              {isStyleMatch ? " ★" : ""}
                            </span>
                            <span className="px-1.5 py-0.2 rounded text-[9px] font-mono bg-blue-500/10 text-blue-300 border border-blue-500/30">
                              {item.role}
                            </span>
                          </div>
                        </div>

                        <div className="text-[10px] font-mono text-obsidian-muted space-y-0.5 mt-1.5">
                          <div className="truncate text-obsidian-secondary">{item.genre}</div>
                          <div>
                            {item.visual_card_count}/8 Cards &bull; {item.state_visual_count}/{item.state_count} States
                          </div>
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          {/* Right: Selected Character Details & Import Options */}
          <div className="lg:col-span-5 overflow-y-auto p-4 space-y-4 bg-canvas/30">
            {selectedBankItem ? (
              <>
                <div className="flex items-start gap-3">
                  <div className="w-16 h-16 rounded-xl overflow-hidden border border-border bg-panel shrink-0">
                    {(selectedBankItem.primary_preview_url || selectedBankItem.closeup_image_url) && (
                      /* eslint-disable-next-line @next/next/no-img-element */
                      <img
                        src={selectedBankItem.primary_preview_url || selectedBankItem.closeup_image_url || ""}
                        alt={selectedBankItem.name}
                        className="w-full h-full object-cover"
                      />
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <h4 className="font-cinzel text-sm font-bold text-obsidian-primary truncate">
                      {selectedBankItem.name}
                    </h4>
                    <div className="text-[11px] font-mono text-obsidian-muted mt-0.5">
                      {selectedBankItem.style_code} &bull; {selectedBankItem.genre}
                    </div>
                    {selectedBankItem.source_project_title && (
                      <div className="text-[10px] font-mono text-obsidian-muted truncate mt-0.5">
                        Asal: {selectedBankItem.source_project_title}
                      </div>
                    )}
                  </div>
                </div>

                {/* Mini Preview of 8 Cards */}
                <div className="grid grid-cols-4 gap-1.5">
                  {[
                    { key: "closeup", label: "Close-Up", url: selectedBankItem.closeup_image_url },
                    { key: "expression", label: "Expr", url: selectedBankItem.expression_image_url },
                    { key: "front", label: "Front", url: selectedBankItem.front_image_url },
                    { key: "side", label: "Side", url: selectedBankItem.side_image_url },
                    { key: "three_quarter", label: "3/4", url: selectedBankItem.three_quarter_image_url },
                    { key: "back", label: "Back", url: selectedBankItem.back_image_url },
                    { key: "tpose", label: "T-Pose", url: selectedBankItem.tpose_image_url },
                    { key: "action", label: "Action", url: selectedBankItem.action_image_url },
                  ].map((c) => (
                    <div
                      key={c.key}
                      className="aspect-square rounded-lg bg-panel border border-border/70 overflow-hidden relative"
                    >
                      {c.url ? (
                        /* eslint-disable-next-line @next/next/no-img-element */
                        <img src={c.url} alt={c.label} className="w-full h-full object-cover" />
                      ) : (
                        <div className="w-full h-full flex items-center justify-center text-[9px] font-mono text-obsidian-muted/50">
                          —
                        </div>
                      )}
                      <span className="absolute bottom-0 inset-x-0 bg-black/65 text-[8px] font-mono text-center text-obsidian-secondary py-0.5">
                        {c.label}
                      </span>
                    </div>
                  ))}
                </div>

                {/* Override Name & Role */}
                <div className="grid grid-cols-2 gap-2">
                  <div>
                    <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                      Nama di Project Ini
                    </label>
                    <input
                      type="text"
                      value={overrideName}
                      onChange={(e) => setOverrideName(e.target.value)}
                      className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary focus:outline-none focus:border-amber-500"
                    />
                  </div>
                  <div>
                    <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                      Role
                    </label>
                    <select
                      value={overrideRole}
                      onChange={(e) => setOverrideRole(e.target.value)}
                      className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
                    >
                      {!DEFAULT_CHARACTER_ROLES.includes(overrideRole) && overrideRole && (
                        <option value={overrideRole}>{overrideRole}</option>
                      )}
                      {DEFAULT_CHARACTER_ROLES.map((r) => (
                        <option key={r} value={r}>
                          {r}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {/* Dynamic State Matrix Options (Default: DNA + Cards only) */}
                <div className="space-y-2">
                  <label className="block text-[10px] font-mono uppercase text-amber-400 font-bold flex items-center gap-1.5">
                    <Layers className="w-3.5 h-3.5" />
                    <span>Opsi Dynamic State Matrix (#State 01–05)</span>
                  </label>

                  {[
                    {
                      id: "dna_only" as const,
                      title: "DNA + Reference Cards saja (State Matrix dikosongkan)",
                      desc: "Direkomendasikan untuk cerita baru — hanya menyalin wajah/DNA & 8 Cards.",
                    },
                    {
                      id: "states_text_only" as const,
                      title: "Salin DNA + Cards + Teks State (#State 01–05 tanpa foto)",
                      desc: "Menyalin deskripsi wardrobe/damage untuk di-render ulang sesuai cerita baru.",
                    },
                    {
                      id: "states_full" as const,
                      title: `Salin Lengkap (DNA + Cards + ${selectedBankItem.state_count} State beserta fotonya)`,
                      desc: "Mengkloning seluruh state visual & file gambarnya ke project baru.",
                    },
                  ].map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => setStateImportMode(opt.id)}
                      className={cn(
                        "w-full text-left p-2.5 rounded-xl border transition-all flex items-start gap-2.5",
                        stateImportMode === opt.id
                          ? "bg-amber-500/10 border-amber-500 text-obsidian-primary"
                          : "bg-panel border-border text-obsidian-secondary hover:border-border/80"
                      )}
                    >
                      <div
                        className={cn(
                          "w-4 h-4 rounded-full border mt-0.5 flex items-center justify-center shrink-0",
                          stateImportMode === opt.id
                            ? "border-amber-500 bg-amber-500 text-canvas"
                            : "border-obsidian-muted"
                        )}
                      >
                        {stateImportMode === opt.id && <Check className="w-2.5 h-2.5 stroke-[3]" />}
                      </div>
                      <div className="min-w-0">
                        <div className="text-[11px] font-semibold leading-snug">{opt.title}</div>
                        <div className="text-[10px] text-obsidian-muted mt-0.5">{opt.desc}</div>
                      </div>
                    </button>
                  ))}
                </div>

                {importError && (
                  <div className="p-2.5 rounded-lg bg-rose-500/10 border border-rose-500/30 text-rose-300 text-[11px] font-mono flex items-center gap-2">
                    <AlertCircle className="w-4 h-4 shrink-0" />
                    <span>{importError}</span>
                  </div>
                )}
              </>
            ) : (
              <div className="h-full flex items-center justify-center text-xs font-mono text-obsidian-muted py-16">
                Pilih salah satu karakter di sebelah kiri untuk melihat detail & opsi import.
              </div>
            )}
          </div>
        </div>

        {/* Footer */}
        <div className="px-5 py-3 border-t border-border bg-elevated/30 flex items-center justify-between gap-3 shrink-0">
          <span className="text-[11px] font-mono text-obsidian-muted">
            Aset gambar akan di-clone terisolasi (aman dari penghapusan project asal).
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={isImporting}
              onClick={onClose}
              className="px-4 py-2 rounded-lg bg-canvas border border-border text-xs font-mono text-obsidian-secondary hover:text-obsidian-primary transition-colors"
            >
              Batal
            </button>
            <button
              type="button"
              disabled={!selectedBankItem || isImporting}
              onClick={handleImport}
              className="px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 disabled:opacity-50 text-canvas font-bold text-xs font-mono flex items-center gap-1.5 shadow-sm transition-colors"
            >
              {isImporting ? (
                <>
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  <span>Meng-import...</span>
                </>
              ) : (
                <>
                  <Sparkles className="w-3.5 h-3.5" />
                  <span>Import ke Project</span>
                </>
              )}
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}
