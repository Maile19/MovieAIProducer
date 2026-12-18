"use client";

import React, { useState, useEffect, useCallback } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  Users,
  Search,
  Sparkles,
  Palette,
  Layers,
  Tag,
  Edit,
  Trash2,
  X,
  Check,
  Loader2,
  AlertCircle,
  Film,
  RefreshCw,
  ArrowRight,
  FolderOpen,
} from "lucide-react";
import AppShell from "@/components/layout/AppShell";
import { useAuth } from "@/hooks/useAuth";
import {
  api,
  CharacterBankItem,
  Project,
} from "@/lib/api";
import {
  DEFAULT_STYLES,
  DEFAULT_GENRES,
  DEFAULT_CHARACTER_ROLES,
} from "@/lib/studio-constants";
import { cn } from "@/lib/utils";

type StateImportMode = "dna_only" | "states_text_only" | "states_full";

export default function CharacterBankPage() {
  const router = useRouter();
  const { isAuthenticated } = useAuth({ requireAuth: true });

  const [mounted, setMounted] = useState(false);
  const [items, setItems] = useState<CharacterBankItem[]>([]);
  const [total, setTotal] = useState(0);
  const [facets, setFacets] = useState<{
    styles: Array<{ code: string; name: string; count: number }>;
    genres: Array<{ value: string; count: number }>;
    roles: Array<{ value: string; count: number }>;
  }>({ styles: [], genres: [], roles: [] });
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [search, setSearch] = useState("");
  const [styleFilter, setStyleFilter] = useState("all");
  const [genreFilter, setGenreFilter] = useState("all");
  const [roleFilter, setRoleFilter] = useState("all");
  const [pageOffset, setPageOffset] = useState(0);
  const pageLimit = 24;

  const [detailItem, setDetailItem] = useState<CharacterBankItem | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  // Edit metadata state inside Detail Modal
  const [isEditingMeta, setIsEditingMeta] = useState(false);
  const [editName, setEditName] = useState("");
  const [editGenre, setEditGenre] = useState("");
  const [editCustomGenre, setEditCustomGenre] = useState("");
  const [editStyle, setEditStyle] = useState("");
  const [editRole, setEditRole] = useState("");
  const [isSavingMeta, setIsSavingMeta] = useState(false);

  // Import to Project state inside Detail Modal
  const [userProjects, setUserProjects] = useState<Project[]>([]);
  const [targetProjectId, setTargetProjectId] = useState("");
  const [stateImportMode, setStateImportMode] = useState<StateImportMode>("states_text_only");
  const [isImporting, setIsImporting] = useState(false);
  const [actionMsg, setActionMsg] = useState<{ text: string; isError?: boolean } | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [isSyncingAll, setIsSyncingAll] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  const loadBank = useCallback(async () => {
    if (!isAuthenticated) return;
    setIsLoading(true);
    setLoadError(null);
    try {
      const res = await api.characterBank.list({
        style_code: styleFilter !== "all" ? styleFilter : undefined,
        genre: genreFilter !== "all" ? genreFilter : undefined,
        role: roleFilter !== "all" ? roleFilter : undefined,
        search: search.trim() || undefined,
        limit: pageLimit,
        offset: pageOffset,
      });
      setItems(res.data || []);
      setTotal(res.pagination?.total ?? (res.data || []).length);
      setFacets(res.facets || { styles: [], genres: [], roles: [] });
    } catch (err: any) {
      setLoadError(err?.message || "Gagal memuat Bank Karakter.");
    } finally {
      setIsLoading(false);
    }
  }, [isAuthenticated, styleFilter, genreFilter, roleFilter, search, pageOffset]);

  useEffect(() => {
    const timer = setTimeout(() => {
      loadBank();
    }, 150);
    return () => clearTimeout(timer);
  }, [loadBank]);

  useEffect(() => {
    if (!isAuthenticated) return;
    api.projects
      .list({ limit: 100 })
      .then((res) => {
        const projs = res.data || [];
        setUserProjects(projs);
        if (projs.length > 0 && !targetProjectId) {
          setTargetProjectId(projs[0].id);
        }
      })
      .catch(() => {});
  }, [isAuthenticated, targetProjectId]);

  const openDetail = async (item: CharacterBankItem) => {
    setDetailItem(item);
    setIsEditingMeta(false);
    setActionMsg(null);
    setStateImportMode("states_text_only");
    setDetailLoading(true);
    try {
      const res = await api.characterBank.get(item.id);
      if (res?.data) {
        setDetailItem(res.data);
      }
    } catch {
      // keep summary item
    } finally {
      setDetailLoading(false);
    }
  };

  const startEditMeta = (item: CharacterBankItem) => {
    setEditName(item.name);
    if (DEFAULT_GENRES.includes(item.genre)) {
      setEditGenre(item.genre);
      setEditCustomGenre("");
    } else {
      setEditGenre("__custom__");
      setEditCustomGenre(item.genre || "");
    }
    setEditStyle(item.style_code);
    setEditRole(item.role);
    setIsEditingMeta(true);
    setActionMsg(null);
  };

  const handleSaveMeta = async () => {
    if (!detailItem) return;
    const resolvedGenre =
      editGenre === "__custom__" ? editCustomGenre.trim() || "Uncategorized" : editGenre;
    setIsSavingMeta(true);
    setActionMsg(null);
    try {
      const res = await api.characterBank.update(detailItem.id, {
        name: editName.trim() || detailItem.name,
        genre: resolvedGenre,
        style_code: editStyle,
        role: editRole,
      });
      setDetailItem(res.data);
      setIsEditingMeta(false);
      setActionMsg({ text: "Metadata Bank Karakter diperbarui." });
      await loadBank();
    } catch (err: any) {
      setActionMsg({ text: err?.message || "Gagal memperbarui metadata.", isError: true });
    } finally {
      setIsSavingMeta(false);
    }
  };

  const handleImportToProject = async () => {
    if (!detailItem || !targetProjectId) return;
    setIsImporting(true);
    setActionMsg(null);
    const includeStates = stateImportMode !== "dna_only";
    const copyStateImages = stateImportMode === "states_full";
    const basePayload = {
      bank_character_id: detailItem.id,
      include_states: includeStates,
      copy_state_images: copyStateImages,
    };
    try {
      await api.characterBank.importToProject(targetProjectId, basePayload);
      const proj = userProjects.find((p) => p.id === targetProjectId);
      setActionMsg({
        text: `Berhasil meng-import '${detailItem.name}' ke '${proj?.title || "Project"}'.`,
      });
    } catch (err: any) {
      const code = (err as any)?.code;
      const dupFlag =
        code === "DUPLICATE_CHARACTER_NAME"
          ? "allow_duplicate_name"
          : code === "NEAR_DUPLICATE_CHARACTER"
            ? "confirm_near_duplicate"
            : null;
      if (dupFlag && window.confirm(`${err?.message || "Kemungkinan duplikat terdeteksi."}\n\nLanjutkan import sebagai karakter terpisah?`)) {
        try {
          await api.characterBank.importToProject(targetProjectId, {
            ...basePayload,
            [dupFlag]: true,
          });
          const proj = userProjects.find((p) => p.id === targetProjectId);
          setActionMsg({
            text: `Berhasil meng-import '${detailItem.name}' ke '${proj?.title || "Project"}'.`,
          });
          return;
        } catch (retryErr: any) {
          setActionMsg({
            text: retryErr?.message || "Gagal meng-import karakter ke project.",
            isError: true,
          });
          return;
        }
      }
      setActionMsg({
        text: err?.message || "Gagal meng-import karakter ke project.",
        isError: true,
      });
    } finally {
      setIsImporting(false);
    }
  };

  const handleDeleteBankEntry = async () => {
    if (!detailItem) return;
    setIsDeleting(true);
    setActionMsg(null);
    try {
      await api.characterBank.delete(detailItem.id);
      setDetailItem(null);
      await loadBank();
    } catch (err: any) {
      setActionMsg({
        text: err?.message || "Gagal menghapus karakter dari Bank.",
        isError: true,
      });
    } finally {
      setIsDeleting(false);
    }
  };

  const handleSyncAllFromProjects = async () => {
    setIsSyncingAll(true);
    try {
      await api.characterBank.sync({});
      await loadBank();
    } finally {
      setIsSyncingAll(false);
    }
  };

  const genreFilterOptions = Array.from(
    new Set([
      ...facets.genres.map((g) => g.value),
      ...DEFAULT_GENRES,
    ])
  );

  return (
    <AppShell>
      <div className="space-y-6">
        {/* Header */}
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 pb-3 border-b border-border/80">
          <div>
            <div className="flex items-center gap-2.5">
              <h1 className="text-2xl sm:text-3xl font-cinzel font-bold text-obsidian-primary tracking-wide">
                Global Character Bank
              </h1>
              <span className="px-2.5 py-0.5 rounded-full text-xs font-mono bg-amber-500/15 text-amber-400 border border-amber-500/40 font-semibold">
                {total} Characters
              </span>
            </div>
            <p className="text-xs sm:text-sm text-obsidian-secondary font-mono mt-1">
              Perpustakaan karakter lintas project siap pakai (DNA, Voice DNA &amp; Reference Cards ter-generate)
            </p>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleSyncAllFromProjects}
              disabled={isSyncingAll}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-panel hover:bg-elevated border border-border text-xs font-mono text-obsidian-secondary hover:text-amber-400 transition-colors disabled:opacity-50"
              title="Sinkronkan semua karakter berfoto dari seluruh project"
            >
              <RefreshCw className={cn("w-3.5 h-3.5", isSyncingAll && "animate-spin")} />
              <span>Sync All Projects</span>
            </button>

            <Link
              href="/dashboard"
              className="flex items-center gap-1.5 px-3.5 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-xs font-mono text-obsidian-primary transition-colors"
            >
              <FolderOpen className="w-3.5 h-3.5 text-amber-500" />
              <span>Production Slate</span>
            </Link>
          </div>
        </div>

        {/* Filters */}
        <div className="grid grid-cols-1 md:grid-cols-12 gap-3 p-3.5 rounded-2xl bg-panel/75 border border-border">
          <div className="md:col-span-4 relative">
            <Search className="w-4 h-4 text-obsidian-muted absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPageOffset(0);
              }}
              placeholder="Cari nama karakter, DNA prompt, atau project..."
              className="w-full pl-9 pr-3 py-2 rounded-xl bg-canvas border border-border text-xs text-obsidian-primary placeholder:text-obsidian-muted focus:outline-none focus:border-amber-500"
            />
          </div>

          <div className="md:col-span-3">
            <select
              value={styleFilter}
              onChange={(e) => {
                setStyleFilter(e.target.value);
                setPageOffset(0);
              }}
              className="w-full px-3 py-2 rounded-xl bg-canvas border border-border text-xs font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
            >
              <option value="all">Semua Visual Style (#Style)</option>
              {DEFAULT_STYLES.map((st) => {
                const cnt = facets.styles.find((f) => f.code === st.code)?.count;
                return (
                  <option key={st.code} value={st.code}>
                    {st.code} - {st.name}{cnt ? ` (${cnt})` : ""}
                  </option>
                );
              })}
            </select>
          </div>

          <div className="md:col-span-2">
            <select
              value={genreFilter}
              onChange={(e) => {
                setGenreFilter(e.target.value);
                setPageOffset(0);
              }}
              className="w-full px-3 py-2 rounded-xl bg-canvas border border-border text-xs font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
            >
              <option value="all">Semua Genre</option>
              {genreFilterOptions.map((g) => {
                const cnt = facets.genres.find((fg) => fg.value.toLowerCase() === g.toLowerCase())?.count;
                return (
                  <option key={g} value={g}>
                    {g}{cnt ? ` (${cnt})` : ""}
                  </option>
                );
              })}
            </select>
          </div>

          <div className="md:col-span-2">
            <select
              value={roleFilter}
              onChange={(e) => {
                setRoleFilter(e.target.value);
                setPageOffset(0);
              }}
              className="w-full px-3 py-2 rounded-xl bg-canvas border border-border text-xs font-mono text-obsidian-primary focus:outline-none focus:border-amber-500"
            >
              <option value="all">Semua Role</option>
              {DEFAULT_CHARACTER_ROLES.map((r) => {
                const cnt = facets.roles.find((fr) => fr.value === r)?.count;
                return (
                  <option key={r} value={r}>
                    {r}{cnt ? ` (${cnt})` : ""}
                  </option>
                );
              })}
            </select>
          </div>

          <div className="md:col-span-1 flex items-center">
            <button
              type="button"
              onClick={() => {
                setSearch("");
                setStyleFilter("all");
                setGenreFilter("all");
                setRoleFilter("all");
                setPageOffset(0);
              }}
              className="w-full py-2 px-2 rounded-xl bg-canvas hover:bg-elevated border border-border text-[11px] font-mono text-obsidian-muted hover:text-obsidian-primary transition-colors"
            >
              Reset
            </button>
          </div>
        </div>

        {/* Gallery Grid */}
        {isLoading ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            {[1, 2, 3, 4].map((i) => (
              <div key={i} className="h-80 rounded-2xl bg-panel border border-border animate-pulse" />
            ))}
          </div>
        ) : loadError ? (
          <div className="p-6 rounded-2xl bg-rose-500/10 border border-rose-500/30 text-rose-300 font-mono text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{loadError}</span>
          </div>
        ) : items.length === 0 ? (
          <div className="p-12 rounded-2xl bg-panel border border-border text-center space-y-3">
            <Users className="w-10 h-10 text-amber-500/60 mx-auto" />
            <h3 className="font-cinzel text-lg font-bold text-obsidian-primary">
              Belum Ada Karakter yang Cocok
            </h3>
            <p className="text-xs font-mono text-obsidian-muted max-w-md mx-auto">
              Karakter akan otomatis masuk ke Bank Karakter segera setelah foto/visualnya berhasil di-generate atau di-upload di Master Production Bible.
            </p>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
              {items.map((item) => {
                const thumb =
                  item.primary_preview_url ||
                  item.closeup_image_url ||
                  item.front_image_url ||
                  "";

                return (
                  <div
                    key={item.id}
                    onClick={() => openDetail(item)}
                    className="group rounded-2xl bg-panel border border-border hover:border-amber-500/50 overflow-hidden shadow-sm hover:shadow-glow transition-all cursor-pointer flex flex-col"
                  >
                    <div className="aspect-square bg-canvas relative overflow-hidden">
                      {thumb ? (
                        /* eslint-disable-next-line @next/next/no-img-element */
                        <img
                          src={thumb}
                          alt={item.name}
                          className="w-full h-full object-cover group-hover:scale-105 transition-transform duration-300"
                        />
                      ) : (
                        <div className="w-full h-full flex items-center justify-center text-obsidian-muted">
                          <Users className="w-10 h-10 opacity-40" />
                        </div>
                      )}

                      {/* Top Badges */}
                      <div className="absolute top-2.5 left-2.5 right-2.5 flex items-center justify-between gap-1">
                        <span className="px-2 py-0.5 rounded-md bg-black/75 backdrop-blur-sm border border-amber-500/40 text-amber-300 font-mono text-[10px] font-bold">
                          {item.style_code}
                        </span>
                        {item.has_2k && (
                          <span className="px-2 py-0.5 rounded-md bg-emerald-500/90 text-canvas font-mono text-[10px] font-bold">
                            2K READY
                          </span>
                        )}
                      </div>

                      {/* Bottom Stats Overlay */}
                      <div className="absolute bottom-0 inset-x-0 bg-gradient-to-t from-black/85 via-black/40 to-transparent p-3 pt-8 flex items-end justify-between gap-2">
                        <span className="px-2 py-0.5 rounded bg-blue-500/20 border border-blue-400/40 text-blue-200 font-mono text-[10px] font-semibold uppercase">
                          {item.role}
                        </span>
                        <span className="text-[10px] font-mono text-obsidian-primary bg-black/60 px-2 py-0.5 rounded border border-white/10">
                          {item.visual_card_count}/8 Cards &bull; {item.state_visual_count}/{item.state_count} States
                        </span>
                      </div>
                    </div>

                    <div className="p-3.5 space-y-2 flex-1 flex flex-col justify-between">
                      <div>
                        <h3 className="font-cinzel font-bold text-sm text-obsidian-primary group-hover:text-amber-400 transition-colors truncate">
                          {item.name}
                        </h3>
                        <div className="flex items-center gap-1.5 mt-1 text-[11px] font-mono text-obsidian-secondary">
                          <Tag className="w-3 h-3 text-amber-500 shrink-0" />
                          <span className="truncate">{item.genre}</span>
                        </div>
                      </div>

                      {item.source_project_title && (
                        <div className="pt-2 border-t border-border/60 flex items-center justify-between text-[10px] font-mono text-obsidian-muted">
                          <span className="truncate flex items-center gap-1">
                            <Film className="w-3 h-3 shrink-0" />
                            <span className="truncate">{item.source_project_title}</span>
                          </span>
                          <ArrowRight className="w-3 h-3 text-amber-500 shrink-0 opacity-0 group-hover:opacity-100 transition-opacity" />
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>

            {/* Pagination */}
            {total > pageLimit && (
              <div className="flex items-center justify-between pt-2 text-xs font-mono text-obsidian-muted">
                <span>
                  Menampilkan {pageOffset + 1}–{Math.min(pageOffset + items.length, total)} dari {total}
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={pageOffset === 0}
                    onClick={() => setPageOffset(Math.max(0, pageOffset - pageLimit))}
                    className="px-3 py-1.5 rounded-lg bg-panel border border-border disabled:opacity-40 hover:text-obsidian-primary"
                  >
                    Prev
                  </button>
                  <button
                    type="button"
                    disabled={pageOffset + pageLimit >= total}
                    onClick={() => setPageOffset(pageOffset + pageLimit)}
                    className="px-3 py-1.5 rounded-lg bg-panel border border-border disabled:opacity-40 hover:text-obsidian-primary"
                  >
                    Next
                  </button>
                </div>
              </div>
            )}
          </>
        )}

        {/* Character Detail & Import Modal */}
        {detailItem && mounted && createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5 bg-black/80 backdrop-blur-sm animate-in fade-in duration-150"
            onClick={() => setDetailItem(null)}
          >
            <div
              className="w-full max-w-5xl max-h-[92vh] rounded-2xl bg-panel border border-border shadow-studio flex flex-col overflow-hidden"
              onClick={(e) => e.stopPropagation()}
            >
              {/* Modal Header */}
              <div className="px-5 py-4 border-b border-border bg-elevated/40 flex items-center justify-between gap-3 shrink-0">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <h2 className="font-cinzel text-lg font-bold text-obsidian-primary truncate">
                      {detailItem.name}
                    </h2>
                    <span className="px-2 py-0.5 rounded text-[10px] font-mono bg-amber-500/15 text-amber-300 border border-amber-500/40 font-bold">
                      {detailItem.style_code}
                    </span>
                    <span className="px-2 py-0.5 rounded text-[10px] font-mono bg-blue-500/15 text-blue-300 border border-blue-500/40">
                      {detailItem.role}
                    </span>
                    <span className="px-2 py-0.5 rounded text-[10px] font-mono bg-emerald-500/15 text-emerald-300 border border-emerald-500/40">
                      {detailItem.genre}
                    </span>
                  </div>
                  <p className="text-[11px] font-mono text-obsidian-muted mt-0.5">
                    Seed: #{detailItem.dna_seed || "—"} &bull; Asal: {detailItem.source_project_title || "Studio Archive"}
                  </p>
                </div>

                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={() => startEditMeta(detailItem)}
                    className="px-2.5 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-xs font-mono text-obsidian-secondary hover:text-amber-400 flex items-center gap-1"
                  >
                    <Edit className="w-3.5 h-3.5" />
                    <span>Edit Genre/Info</span>
                  </button>
                  <button
                    type="button"
                    disabled={isDeleting}
                    onClick={handleDeleteBankEntry}
                    className="px-2.5 py-1.5 rounded-lg bg-rose-500/10 hover:bg-rose-500/20 border border-rose-500/30 text-xs font-mono text-rose-400 flex items-center gap-1 disabled:opacity-50"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                    <span>Hapus</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setDetailItem(null)}
                    className="p-1.5 rounded-lg text-obsidian-muted hover:text-obsidian-primary hover:bg-canvas"
                  >
                    <X className="w-5 h-5" />
                  </button>
                </div>
              </div>

              {/* Modal Body */}
              <div className="flex-1 overflow-y-auto p-5 space-y-5">
                {actionMsg && (
                  <div
                    className={cn(
                      "p-3 rounded-xl border text-xs font-mono flex items-center justify-between gap-2",
                      actionMsg.isError
                        ? "bg-rose-500/10 border-rose-500/30 text-rose-300"
                        : "bg-emerald-500/10 border-emerald-500/30 text-emerald-300"
                    )}
                  >
                    <span>{actionMsg.text}</span>
                    {!actionMsg.isError && targetProjectId && (
                      <button
                        type="button"
                        onClick={() => router.push(`/projects/${targetProjectId}/bible`)}
                        className="px-2.5 py-1 rounded bg-emerald-500 text-canvas font-bold text-[11px] shrink-0"
                      >
                        Buka MPB Project →
                      </button>
                    )}
                  </div>
                )}

                {/* Edit Metadata Form */}
                {isEditingMeta && (
                  <div className="p-4 rounded-xl bg-canvas border border-amber-500/40 space-y-3">
                    <h4 className="text-xs font-mono font-bold uppercase text-amber-400">
                      Edit Metadata Katalog Bank Karakter
                    </h4>
                    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                      <div>
                        <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                          Nama
                        </label>
                        <input
                          type="text"
                          value={editName}
                          onChange={(e) => setEditName(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                        />
                      </div>
                      <div>
                        <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                          Visual Style (#Style)
                        </label>
                        <select
                          value={editStyle}
                          onChange={(e) => setEditStyle(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
                        >
                          {DEFAULT_STYLES.map((s) => (
                            <option key={s.code} value={s.code}>
                              {s.code} - {s.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div>
                        <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                          Genre
                        </label>
                        <select
                          value={editGenre}
                          onChange={(e) => setEditGenre(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
                        >
                          {DEFAULT_GENRES.map((g) => (
                            <option key={g} value={g}>
                              {g}
                            </option>
                          ))}
                          <option value="__custom__">Custom Genre...</option>
                        </select>
                        {editGenre === "__custom__" && (
                          <input
                            type="text"
                            value={editCustomGenre}
                            onChange={(e) => setEditCustomGenre(e.target.value)}
                            placeholder="Ketik genre..."
                            className="mt-1.5 w-full px-2.5 py-1 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                          />
                        )}
                      </div>
                      <div>
                        <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                          Role
                        </label>
                        <select
                          value={editRole}
                          onChange={(e) => setEditRole(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
                        >
                          {!DEFAULT_CHARACTER_ROLES.includes(editRole) && editRole && (
                            <option value={editRole}>{editRole}</option>
                          )}
                          {DEFAULT_CHARACTER_ROLES.map((r) => (
                            <option key={r} value={r}>
                              {r}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                    <div className="flex justify-end gap-2">
                      <button
                        type="button"
                        onClick={() => setIsEditingMeta(false)}
                        className="px-3 py-1.5 rounded-lg text-xs font-mono text-obsidian-muted hover:text-obsidian-primary"
                      >
                        Batal
                      </button>
                      <button
                        type="button"
                        disabled={isSavingMeta}
                        onClick={handleSaveMeta}
                        className="px-3.5 py-1.5 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs font-mono flex items-center gap-1"
                      >
                        {isSavingMeta ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                        <span>Simpan Metadata</span>
                      </button>
                    </div>
                  </div>
                )}

                {/* Reference Cards 1-8 */}
                <div className="space-y-2">
                  <h4 className="text-xs font-mono font-bold uppercase text-amber-400 flex items-center gap-1.5">
                    <Palette className="w-3.5 h-3.5" />
                    <span>Reference Cards ({detailItem.visual_card_count}/8)</span>
                  </h4>
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                    {[
                      { label: "1. Close-Up Master", url: detailItem.closeup_image_url },
                      { label: "2. Expression Sheet", url: detailItem.expression_image_url },
                      { label: "3. Front Full Body", url: detailItem.front_image_url },
                      { label: "4. Side Profile", url: detailItem.side_image_url },
                      { label: "5. 3/4 Turnaround", url: detailItem.three_quarter_image_url },
                      { label: "6. Back View", url: detailItem.back_image_url },
                      { label: "7. T-Pose", url: detailItem.tpose_image_url },
                      { label: "8. Action Pose", url: detailItem.action_image_url },
                    ].map((card) => (
                      <div key={card.label} className="rounded-xl bg-canvas border border-border overflow-hidden">
                        <div className="aspect-square bg-panel">
                          {card.url ? (
                            /* eslint-disable-next-line @next/next/no-img-element */
                            <img src={card.url} alt={card.label} className="w-full h-full object-cover" />
                          ) : (
                            <div className="w-full h-full flex items-center justify-center text-[10px] font-mono text-obsidian-muted/50">
                              Belum ada
                            </div>
                          )}
                        </div>
                        <div className="px-2 py-1.5 text-[10px] font-mono text-obsidian-secondary truncate border-t border-border/60">
                          {card.label}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                {/* DNA & Voice DNA */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
                  <div className="p-3.5 rounded-xl bg-canvas border border-border space-y-1">
                    <div className="text-[10px] font-mono uppercase text-amber-400 font-bold">
                      Base Visual DNA Prompt
                    </div>
                    <p className="text-obsidian-secondary font-mono text-[11px] leading-relaxed">
                      {detailItem.base_prompt}
                    </p>
                  </div>
                  <div className="p-3.5 rounded-xl bg-canvas border border-border space-y-2">
                    <div>
                      <div className="text-[10px] font-mono uppercase text-amber-400 font-bold">
                        Narrative Summary
                      </div>
                      <p className="text-obsidian-secondary text-[11px] leading-relaxed mt-0.5">
                        {detailItem.narrative_summary || "—"}
                      </p>
                    </div>
                    <div>
                      <div className="text-[10px] font-mono uppercase text-amber-400 font-bold">
                        Voice DNA Profile
                      </div>
                      <p className="text-obsidian-secondary font-mono text-[11px] leading-relaxed mt-0.5">
                        {detailItem.voice_dna_profile || "—"}
                      </p>
                    </div>
                  </div>
                </div>

                {/* Dynamic State Matrix Snapshot */}
                <div className="space-y-2">
                  <h4 className="text-xs font-mono font-bold uppercase text-amber-400 flex items-center gap-1.5">
                    <Layers className="w-3.5 h-3.5" />
                    <span>Dynamic State Matrix Snapshot ({detailItem.state_count} States)</span>
                    {detailLoading && <Loader2 className="w-3 h-3 animate-spin" />}
                  </h4>
                  {(detailItem.states_snapshot || []).length === 0 ? (
                    <p className="text-xs font-mono text-obsidian-muted">Tidak ada state snapshot tersimpan.</p>
                  ) : (
                    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-2.5">
                      {(detailItem.states_snapshot || []).map((st) => (
                        <div key={st.state_code} className="rounded-xl bg-canvas border border-border overflow-hidden">
                          <div className="aspect-square bg-panel">
                            {st.image_url ? (
                              /* eslint-disable-next-line @next/next/no-img-element */
                              <img src={st.image_url} alt={st.state_code} className="w-full h-full object-cover" />
                            ) : (
                              <div className="w-full h-full flex items-center justify-center text-[10px] font-mono text-obsidian-muted/50">
                                Teks saja
                              </div>
                            )}
                          </div>
                          <div className="p-2 space-y-0.5 text-[10px] font-mono">
                            <div className="text-amber-400 font-bold">{st.state_code}</div>
                            <div className="text-obsidian-primary font-semibold truncate">{st.state_label || st.state_code}</div>
                            <div className="text-obsidian-muted line-clamp-2">{st.wardrobe}</div>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                {/* Quick Import to Project */}
                <div className="p-4 rounded-xl bg-amber-500/5 border border-amber-500/30 space-y-3">
                  <h4 className="text-xs font-mono font-bold uppercase text-amber-400 flex items-center gap-1.5">
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>Pakai / Import Karakter Ini ke Project</span>
                  </h4>
                  <div className="grid grid-cols-1 md:grid-cols-12 gap-3 items-end">
                    <div className="md:col-span-5">
                      <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                        Pilih Target Project
                      </label>
                      <select
                        value={targetProjectId}
                        onChange={(e) => setTargetProjectId(e.target.value)}
                        className="w-full px-3 py-2 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                      >
                        {userProjects.length === 0 ? (
                          <option value="">Belum ada project</option>
                        ) : (
                          userProjects.map((p) => (
                            <option key={p.id} value={p.id}>
                              {p.title} ({p.target_style_code})
                            </option>
                          ))
                        )}
                      </select>
                    </div>
                    <div className="md:col-span-5">
                      <label className="block text-[10px] font-mono uppercase text-obsidian-muted mb-1">
                        Mode Dynamic State Matrix
                      </label>
                      <select
                        value={stateImportMode}
                        onChange={(e) => setStateImportMode(e.target.value as StateImportMode)}
                        className="w-full px-3 py-2 rounded-lg bg-panel border border-border text-xs text-obsidian-primary"
                      >
                        <option value="dna_only">DNA + Reference Cards saja (State dikosongkan)</option>
                        <option value="states_text_only">DNA + Cards + Teks State (tanpa foto state)</option>
                        <option value="states_full">Salin Lengkap (DNA + Cards + State beserta foto)</option>
                      </select>
                    </div>
                    <div className="md:col-span-2">
                      <button
                        type="button"
                        disabled={!targetProjectId || isImporting}
                        onClick={handleImportToProject}
                        className="w-full py-2 px-3 rounded-lg bg-amber-500 hover:bg-amber-600 disabled:opacity-50 text-canvas font-bold text-xs font-mono flex items-center justify-center gap-1.5"
                      >
                        {isImporting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Sparkles className="w-3.5 h-3.5" />}
                        <span>Import</span>
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>,
          document.body
        )}
      </div>
    </AppShell>
  );
}
