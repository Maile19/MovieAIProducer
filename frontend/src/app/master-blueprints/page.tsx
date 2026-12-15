"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import AppShell from "@/components/layout/AppShell";
import { useAuth } from "@/hooks/useAuth";
import {
  api,
  getErrorMessage,
  type ScreenwriterBlueprint,
  type BlueprintSrtRef,
} from "@/lib/api";
import { cn } from "@/lib/utils";
import {
  AlertTriangle,
  BookOpen,
  Check,
  CheckCircle2,
  Copy,
  Loader2,
  Plus,
  Power,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";

const READINESS_OPTIONS = [
  { value: "draft", label: "Draft" },
  { value: "siap_pakai", label: "Siap Pakai" },
  { value: "sempurna", label: "Sempurna" },
] as const;

type ReadinessValue = (typeof READINESS_OPTIONS)[number]["value"];

function readinessBadge(status: string) {
  const normalized = (status || "draft").toLowerCase();
  if (normalized === "sempurna") {
    return {
      text: "SEMPURNA",
      className: "bg-emerald-500/15 text-emerald-400 border-emerald-500/30",
    };
  }
  if (normalized === "siap_pakai") {
    return {
      text: "SIAP PAKAI",
      className: "bg-amber-500/15 text-amber-400 border-amber-500/30",
    };
  }
  return {
    text: "DRAFT",
    className: "bg-obsidian-muted/20 text-obsidian-muted border-border",
  };
}

/** Split stored content into the narrative prompt block and the structured rest. */
function splitContent(content: Record<string, any> | undefined | null): {
  promptBlock: string;
  rest: Record<string, any>;
} {
  const source = content && typeof content === "object" ? content : {};
  const { prompt_block: promptBlock, ...rest } = source as Record<string, any>;
  return {
    promptBlock: typeof promptBlock === "string" ? promptBlock : "",
    rest,
  };
}

/** Render .srt references as one editable line per entry: `path | label`. */
function srtRefsToText(refs: BlueprintSrtRef[] | undefined | null): string {
  if (!Array.isArray(refs)) return "";
  return refs
    .filter((r) => r && typeof r === "object")
    .map((r) => (r.label && r.label !== r.path ? `${r.path} | ${r.label}` : r.path))
    .join("\n");
}

function textToSrtRefs(text: string): BlueprintSrtRef[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const [path, ...labelParts] = line.split("|");
      const trimmedPath = path.trim();
      const label = labelParts.join("|").trim();
      return label ? { path: trimmedPath, label } : { path: trimmedPath };
    });
}

export default function MasterBlueprintsPage() {
  const { isAuthenticated } = useAuth({ requireAuth: true });

  const [blueprints, setBlueprints] = useState<ScreenwriterBlueprint[]>([]);
  const [total, setTotal] = useState(0);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [listPage, setListPage] = useState(0);
  const [selectedDetail, setSelectedDetail] = useState<ScreenwriterBlueprint | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const LIST_PAGE_SIZE = 25;

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [isLoadingDetail, setIsLoadingDetail] = useState(false);

  // Editor drafts
  const [draftName, setDraftName] = useState("");
  const [draftTagline, setDraftTagline] = useState("");
  const [draftDescription, setDraftDescription] = useState("");
  const [draftReadiness, setDraftReadiness] = useState<ReadinessValue>("draft");
  const [draftPromptBlock, setDraftPromptBlock] = useState("");
  const [draftContentJson, setDraftContentJson] = useState("{}");
  const [draftSrtText, setDraftSrtText] = useState("");
  const [draftUpdatedAt, setDraftUpdatedAt] = useState<string | null>(null);
  const [editorMode, setEditorMode] = useState<"narrative" | "json">("narrative");

  const [isSaving, setIsSaving] = useState(false);
  const [activatingId, setActivatingId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  // New blueprint form
  const [isNewFormOpen, setIsNewFormOpen] = useState(false);
  const [newName, setNewName] = useState("");
  const [newVersion, setNewVersion] = useState("1.0.0");
  const [newReadiness, setNewReadiness] = useState<ReadinessValue>("draft");
  const [newTagline, setNewTagline] = useState("");
  const [newPromptBlock, setNewPromptBlock] = useState("");
  const [isCreating, setIsCreating] = useState(false);

  const [notification, setNotification] = useState<{
    type: "success" | "error" | "info";
    message: string;
  } | null>(null);

  const showNotification = useCallback(
    (message: string, type: "success" | "error" | "info" = "success") => {
      setNotification({ message, type });
      window.setTimeout(() => setNotification(null), 4500);
    },
    []
  );

  const selectedBlueprint = useMemo(
    () => blueprints.find((bp) => bp.id === selectedId) || selectedDetail,
    [blueprints, selectedId, selectedDetail]
  );

  const totalPages = Math.max(1, Math.ceil(total / LIST_PAGE_SIZE));
  const safeListPage = Math.min(listPage, totalPages - 1);

  const activeBlueprint = useMemo(
    () => blueprints.find((bp) => bp.is_active) || null,
    [blueprints]
  );

  const loadDraftsFromBlueprint = useCallback((bp: ScreenwriterBlueprint) => {
    const { promptBlock, rest } = splitContent(bp.content);
    setDraftName(bp.name || "");
    setDraftTagline(bp.tagline || "");
    setDraftDescription(bp.description || "");
    setDraftReadiness(
      READINESS_OPTIONS.some((o) => o.value === bp.readiness_status)
        ? (bp.readiness_status as ReadinessValue)
        : "draft"
    );
    setDraftPromptBlock(promptBlock);
    setDraftContentJson(JSON.stringify(rest, null, 2));
    setDraftSrtText(srtRefsToText(bp.evaluation_srt_refs));
    setDraftUpdatedAt(bp.updated_at || null);
    setSelectedDetail(bp);
  }, []);

  const loadBlueprints = useCallback(
    async (preferId?: string | null, pageOverride?: number) => {
      if (!isAuthenticated) return;
      setIsLoading(true);
      setLoadError(null);
      const page = pageOverride ?? listPage;
      try {
        const res = await api.screenwriterBlueprints.list({
          limit: LIST_PAGE_SIZE,
          offset: page * LIST_PAGE_SIZE,
          include_content: true,
        });
        const rows = res.data || [];
        setBlueprints(rows);
        setTotal(res.pagination?.total ?? rows.length);
        setListPage(page);

        const targetId =
          preferId ||
          (selectedId && rows.some((r) => r.id === selectedId) ? selectedId : null) ||
          rows.find((r) => r.is_active)?.id ||
          rows[0]?.id ||
          null;
        setSelectedId(targetId);
        const target = rows.find((r) => r.id === targetId);
        if (target) {
          loadDraftsFromBlueprint(target);
        } else if (targetId) {
          // Selected row lives on another page: load it directly by id.
          try {
            const detail = await api.screenwriterBlueprints.get(targetId);
            if (detail?.data) loadDraftsFromBlueprint(detail.data);
          } catch {
            // Keep previous editor content; list remains usable.
          }
        }
      } catch (err) {
        setLoadError(getErrorMessage(err, "Gagal memuat Master Blueprint."));
      } finally {
        setIsLoading(false);
      }
    },
    [isAuthenticated, selectedId, loadDraftsFromBlueprint, listPage]
  );

  useEffect(() => {
    if (isAuthenticated) {
      loadBlueprints();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isAuthenticated]);

  const handleSelect = async (bp: ScreenwriterBlueprint) => {
    setSelectedId(bp.id);
    loadDraftsFromBlueprint(bp);
    // Refresh from the detail endpoint so the editor always holds server state.
    setIsLoadingDetail(true);
    try {
      const res = await api.screenwriterBlueprints.get(bp.id, bp.version);
      if (res?.data) {
        setBlueprints((prev) => prev.map((r) => (r.id === res.data.id ? res.data : r)));
        loadDraftsFromBlueprint(res.data);
      }
    } catch {
      // Keep list snapshot; editing still works against the loaded row.
    } finally {
      setIsLoadingDetail(false);
    }
  };

  const handleSave = async () => {
    if (!selectedBlueprint) return;
    setSaveError(null);
    const badSrt = textToSrtRefs(draftSrtText).find((r) => !r.path.toLowerCase().endsWith(".srt"));
    if (badSrt) {
      const msg = `Rujukan SRT tidak valid (harus .srt): ${badSrt.path}`;
      setSaveError(msg);
      showNotification(msg, "error");
      return;
    }
    let structuredContent: Record<string, any> = {};
    if (editorMode === "json" || draftContentJson.trim()) {
      try {
        const parsed = JSON.parse(draftContentJson || "{}");
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error("Konten JSON harus berupa object.");
        }
        structuredContent = parsed as Record<string, any>;
      } catch (err) {
        showNotification(
          `JSON konten tidak valid: ${getErrorMessage(err, "periksa format object")}`,
          "error"
        );
        return;
      }
    }

    const payloadContent: Record<string, any> = {
      ...structuredContent,
      prompt_block: draftPromptBlock,
    };

    setIsSaving(true);
    try {
      const res = await api.screenwriterBlueprints.update(selectedBlueprint.id, {
        name: draftName.trim() || selectedBlueprint.name,
        tagline: draftTagline,
        description: draftDescription,
        readiness_status: draftReadiness,
        content: payloadContent,
        evaluation_srt_refs: textToSrtRefs(draftSrtText),
        expected_updated_at: draftUpdatedAt,
      });
      showNotification(
        `Blueprint "${res.data.name}" v${res.data.version} disimpan (${res.data.readiness_label || res.data.readiness_status}).`
      );
      await loadBlueprints(res.data.id);
    } catch (err) {
      const rawMsg = getErrorMessage(err, "Gagal menyimpan blueprint.");
      const msg = /409|conflict|modified by another/i.test(rawMsg)
        ? "Konflik: blueprint telah diubah pengguna lain. Muat ulang sebelum menyimpan lagi."
        : rawMsg;
      setSaveError(msg);
      showNotification(msg, "error");
    } finally {
      setIsSaving(false);
    }
  };

  const handleRecordEvaluation = async () => {
    if (!selectedBlueprint) return;
    const refs = textToSrtRefs(draftSrtText);
    if (!refs.length) {
      setSaveError("Tambahkan minimal satu rujukan .srt sebelum mencatat evaluasi.");
      return;
    }
    const bad = refs.find((r) => !r.path.toLowerCase().endsWith(".srt"));
    if (bad) {
      setSaveError(`Rujukan SRT tidak valid (harus .srt): ${bad.path}`);
      return;
    }
    setSaveError(null);
    try {
      const res = await api.screenwriterBlueprints.recordEvaluation(selectedBlueprint.id, {
        srt_refs: refs,
        readiness_status: draftReadiness,
        note: "Recorded from Master Blueprint UI",
      });
      const suggestion = res.evaluation?.readiness_suggestion;
      showNotification(
        `Evaluasi tercatat untuk "${res.data.name}" v${res.data.version}` +
          (suggestion ? ` — saran kesiapan: ${suggestion}` : "")
      );
      await loadBlueprints(res.data.id);
    } catch (err) {
      setSaveError(getErrorMessage(err, "Gagal mencatat evaluasi SRT."));
    }
  };

  const handleActivate = async (bp: ScreenwriterBlueprint) => {
    setActivatingId(bp.id);
    try {
      await api.screenwriterBlueprints.activate(bp.id);
      showNotification(`Blueprint "${bp.name}" v${bp.version} sekarang AKTIF.`);
      await loadBlueprints(bp.id);
    } catch (err) {
      showNotification(getErrorMessage(err, "Gagal mengaktifkan blueprint."), "error");
    } finally {
      setActivatingId(null);
    }
  };

  const handleDelete = async (bp: ScreenwriterBlueprint) => {
    if (bp.is_system) {
      showNotification("Blueprint sistem tidak dapat dihapus.", "error");
      return;
    }
    if (bp.is_active) {
      showNotification("Aktifkan blueprint lain dulu sebelum menghapus yang aktif.", "error");
      return;
    }
    if (typeof window !== "undefined" && !window.confirm(`Hapus blueprint "${bp.name}" v${bp.version}?`)) {
      return;
    }
    setDeletingId(bp.id);
    try {
      await api.screenwriterBlueprints.remove(bp.id);
      showNotification(`Blueprint "${bp.name}" v${bp.version} dihapus.`, "info");
      await loadBlueprints(selectedId === bp.id ? null : selectedId);
    } catch (err) {
      showNotification(getErrorMessage(err, "Gagal menghapus blueprint."), "error");
    } finally {
      setDeletingId(null);
    }
  };

  const handleCreate = async () => {
    if (!newName.trim()) {
      showNotification("Nama blueprint wajib diisi.", "error");
      return;
    }
    if (!/^v?\d+(\.\d+){0,2}([-.+][0-9A-Za-z.-]+)?$/.test(newVersion.trim() || "1.0.0")) {
      showNotification("Versi harus semver-like, mis. 1.0.0.", "error");
      return;
    }
    let content: Record<string, any> = {};
    if (newPromptBlock.trim()) {
      content = { prompt_block: newPromptBlock };
    }
    setIsCreating(true);
    try {
      const res = await api.screenwriterBlueprints.create({
        name: newName.trim(),
        version: newVersion.trim() || "1.0.0",
        tagline: newTagline,
        content,
        readiness_status: newReadiness,
      });
      showNotification(`Blueprint "${res.data.name}" v${res.data.version} dibuat.`);
      setNewName("");
      setNewVersion("1.0.0");
      setNewTagline("");
      setNewPromptBlock("");
      setNewReadiness("draft");
      setIsNewFormOpen(false);
      await loadBlueprints(res.data.id);
    } catch (err) {
      showNotification(getErrorMessage(err, "Gagal membuat blueprint baru."), "error");
    } finally {
      setIsCreating(false);
    }
  };

  const copyToClipboard = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      showNotification(`${label} disalin ke clipboard.`, "info");
    } catch {
      showNotification("Clipboard tidak tersedia di browser ini.", "error");
    }
  };

  return (
    <AppShell>
      <div className="max-w-[1440px] mx-auto px-4 sm:px-6 lg:px-8 py-8 space-y-6 font-sans">
        {/* Toast */}
        {notification && (
          <div
            className={cn(
              "fixed bottom-6 right-6 z-50 px-4 py-3 rounded-lg shadow-studio border text-xs font-medium flex items-center gap-2 animate-in fade-in slide-in-from-bottom-5 duration-200 max-w-sm",
              notification.type === "error"
                ? "bg-rose-950/90 border-rose-500/50 text-rose-200"
                : notification.type === "info"
                ? "bg-blue-950/90 border-blue-500/50 text-blue-200"
                : "bg-emerald-950/90 border-emerald-500/50 text-emerald-200"
            )}
          >
            {notification.type === "error" ? (
              <AlertTriangle className="w-4 h-4 shrink-0" />
            ) : notification.type === "info" ? (
              <Loader2 className="w-4 h-4 animate-spin shrink-0" />
            ) : (
              <CheckCircle2 className="w-4 h-4 shrink-0" />
            )}
            <span>{notification.message}</span>
          </div>
        )}

        {/* Header */}
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 border-b border-border pb-6">
          <div>
            <div className="flex items-center gap-2.5">
              <div className="p-2 rounded-lg bg-canvas border border-border text-amber-500">
                <BookOpen className="w-5 h-5" />
              </div>
              <h1 className="font-cinzel text-xl sm:text-2xl font-bold uppercase tracking-wider text-obsidian-primary">
                Master Blueprint
              </h1>
            </div>
            <p className="mt-1 text-xs text-obsidian-muted">
              Registry dinamis Polya AI Screenwriter — versi, status kesiapan, dan rujukan evaluasi{" "}
              <span className="font-mono text-amber-400">.srt</span>. Blueprint aktif dipakai langsung
              oleh alur screenwriter saat runtime.
            </p>
          </div>

          <div className="flex items-center gap-3">
            <div className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-panel border border-border">
              <span className="text-xs font-mono text-obsidian-secondary">Aktif:</span>
              <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[10px] font-mono font-bold bg-emerald-500/20 text-emerald-400 border border-emerald-500/40">
                <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse" />
                {activeBlueprint
                  ? `v${activeBlueprint.version}`
                  : "BELUM ADA"}
              </span>
            </div>
            <button
              type="button"
              onClick={() => loadBlueprints()}
              disabled={isLoading}
              className="p-2 rounded-lg bg-panel hover:bg-elevated border border-border text-obsidian-secondary hover:text-obsidian-primary transition-colors disabled:opacity-50"
              title="Muat ulang daftar"
            >
              <RefreshCw className={cn("w-4 h-4", isLoading && "animate-spin")} />
            </button>
            <button
              type="button"
              onClick={() => setIsNewFormOpen((v) => !v)}
              className="flex items-center gap-2 px-4 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs shadow-glow transition-all"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>New Blueprint</span>
            </button>
          </div>
        </div>

        {/* New Blueprint form */}
        {isNewFormOpen && (
          <section className="p-5 rounded-xl bg-panel border border-amber-500/30 shadow-studio space-y-4">
            <div className="flex items-center justify-between border-b border-border/70 pb-3">
              <h2 className="font-cinzel text-sm font-bold uppercase tracking-wider text-obsidian-primary">
                New Blueprint
              </h2>
              <button
                type="button"
                onClick={() => setIsNewFormOpen(false)}
                className="text-obsidian-muted hover:text-obsidian-primary transition-colors"
                title="Tutup form"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
              <div className="space-y-1.5 md:col-span-2">
                <label className="text-[11px] font-mono text-obsidian-secondary">Nama Blueprint *</label>
                <input
                  type="text"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  placeholder="Polya Master Blueprint v2.1"
                  className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs focus:outline-none focus:border-amber-500 transition-colors"
                />
              </div>
              <div className="space-y-1.5">
                <label className="text-[11px] font-mono text-obsidian-secondary">Versi</label>
                <input
                  type="text"
                  value={newVersion}
                  onChange={(e) => setNewVersion(e.target.value)}
                  placeholder="1.0.0"
                  className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono focus:outline-none focus:border-amber-500 transition-colors"
                />
              </div>
              <div className="space-y-1.5">
                <label className="text-[11px] font-mono text-obsidian-secondary">Status Kesiapan</label>
                <select
                  value={newReadiness}
                  onChange={(e) => setNewReadiness(e.target.value as ReadinessValue)}
                  className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono focus:outline-none focus:border-amber-500 transition-colors"
                >
                  {READINESS_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="space-y-1.5">
              <label className="text-[11px] font-mono text-obsidian-secondary">Tagline</label>
              <input
                type="text"
                value={newTagline}
                onChange={(e) => setNewTagline(e.target.value)}
                placeholder="Struktur 4-act 50 scene dengan retensi Hollywood"
                className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs focus:outline-none focus:border-amber-500 transition-colors"
              />
            </div>

            <div className="space-y-1.5">
              <label className="text-[11px] font-mono text-obsidian-secondary">
                Isi / Konten Naskah (prompt block)
              </label>
              <textarea
                value={newPromptBlock}
                onChange={(e) => setNewPromptBlock(e.target.value)}
                rows={10}
                placeholder="Tempelkan isi master blueprint di sini..."
                className="w-full px-3 py-2 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono leading-relaxed focus:outline-none focus:border-amber-500 transition-colors resize-y"
              />
            </div>

            <div className="flex justify-end gap-3 pt-1">
              <button
                type="button"
                onClick={() => setIsNewFormOpen(false)}
                className="px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-medium transition-colors"
              >
                Batal
              </button>
              <button
                type="button"
                onClick={handleCreate}
                disabled={isCreating}
                className="flex items-center gap-2 px-5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs shadow-glow transition-all disabled:opacity-50"
              >
                {isCreating ? (
                  <>
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    <span>Menyimpan...</span>
                  </>
                ) : (
                  <>
                    <Check className="w-3.5 h-3.5" />
                    <span>Simpan Blueprint</span>
                  </>
                )}
              </button>
            </div>
          </section>
        )}

        {loadError && (
          <div className="p-4 rounded-lg bg-rose-500/10 border border-rose-500/30 text-rose-300 text-xs font-mono">
            {loadError}
          </div>
        )}

        {/* Split: list + editor */}
        <div className="grid grid-cols-1 xl:grid-cols-[380px_minmax(0,1fr)] gap-6 items-start">
          {/* List */}
          <section className="rounded-xl bg-panel border border-border shadow-studio overflow-hidden">
            <div className="flex items-center justify-between px-4 py-3 border-b border-border/70">
              <h2 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary">
                Daftar Blueprint
              </h2>
              <span className="text-[10px] font-mono text-obsidian-muted">{total} entri</span>
            </div>

            {isLoading ? (
              <div className="p-4 space-y-2">
                {[1, 2, 3].map((i) => (
                  <div key={i} className="h-16 rounded-lg bg-canvas border border-border/50 animate-pulse" />
                ))}
              </div>
            ) : blueprints.length === 0 ? (
              <div className="p-6 text-center text-xs text-obsidian-muted font-mono border border-dashed border-border/50 m-4 rounded-lg">
                Belum ada blueprint. Gunakan tombol New Blueprint.
              </div>
            ) : (
              <div className="max-h-[70vh] overflow-y-auto divide-y divide-border/50">
                {blueprints.map((bp) => {
                  const badge = readinessBadge(bp.readiness_status);
                  const isSelected = bp.id === selectedId;
                  return (
                    <div
                      key={bp.id}
                      className={cn(
                        "px-4 py-3 transition-colors cursor-pointer",
                        isSelected ? "bg-amber-500/10" : "hover:bg-canvas"
                      )}
                      onClick={() => handleSelect(bp)}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className="text-xs font-semibold text-obsidian-primary truncate">
                              {bp.name}
                            </span>
                            {bp.is_active && (
                              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[9px] font-mono font-bold bg-emerald-500/15 text-emerald-400 border border-emerald-500/40">
                                <span className="w-1 h-1 rounded-full bg-emerald-400 animate-pulse" />
                                AKTIF
                              </span>
                            )}
                            {bp.is_system && (
                              <span className="px-1.5 py-0.5 rounded text-[9px] font-mono bg-canvas border border-border text-obsidian-muted">
                                SISTEM
                              </span>
                            )}
                          </div>
                          <div className="mt-1 flex items-center gap-2 text-[10px] font-mono text-obsidian-muted">
                            <span className="text-amber-400">v{bp.version}</span>
                            <span>•</span>
                            <span className="truncate">{bp.slug}</span>
                          </div>
                        </div>
                        <span
                          className={cn(
                            "shrink-0 px-1.5 py-0.5 rounded text-[9px] font-mono font-bold border",
                            badge.className
                          )}
                        >
                          {badge.text}
                        </span>
                      </div>

                      <div className="mt-2 flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleActivate(bp);
                          }}
                          disabled={bp.is_active || activatingId === bp.id || bp.readiness_status === "draft"}
                          title={bp.readiness_status === "draft" ? "Blueprint draft tidak dapat diaktifkan — setel kesiapan ke Siap Pakai/Sempurna dulu" : undefined}
                          className={cn(
                            "flex items-center gap-1 px-2 py-1 rounded text-[10px] font-mono font-bold border transition-colors",
                            bp.is_active
                              ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-400 cursor-default"
                              : "bg-canvas hover:bg-elevated border-border text-obsidian-secondary hover:text-amber-400 disabled:opacity-50"
                          )}
                        >
                          {activatingId === bp.id ? (
                            <Loader2 className="w-2.5 h-2.5 animate-spin" />
                          ) : (
                            <Power className="w-2.5 h-2.5" />
                          )}
                          <span>{bp.is_active ? "AKTIF" : "Aktifkan"}</span>
                        </button>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDelete(bp);
                          }}
                          disabled={bp.is_system || bp.is_active || deletingId === bp.id}
                          className="flex items-center gap-1 px-2 py-1 rounded text-[10px] font-mono border bg-canvas border-border text-obsidian-muted hover:text-rose-400 transition-colors disabled:opacity-30"
                          title={
                            bp.is_system
                              ? "Blueprint sistem tidak dapat dihapus"
                              : bp.is_active
                              ? "Nonaktifkan dulu"
                              : "Hapus blueprint"
                          }
                        >
                          {deletingId === bp.id ? (
                            <Loader2 className="w-2.5 h-2.5 animate-spin" />
                          ) : (
                            <Trash2 className="w-2.5 h-2.5" />
                          )}
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
            {total > LIST_PAGE_SIZE && (
              <div className="flex items-center justify-between px-4 py-2 border-t border-border/60 text-[11px] font-mono text-obsidian-muted">
                <button
                  type="button"
                  onClick={() => loadBlueprints(selectedId, Math.max(0, safeListPage - 1))}
                  disabled={safeListPage === 0}
                  className="px-2 py-1 rounded border border-border disabled:opacity-40"
                >
                  Prev
                </button>
                <span>
                  Halaman {safeListPage + 1}/{totalPages} • {total} entri
                </span>
                <button
                  type="button"
                  onClick={() => loadBlueprints(selectedId, Math.min(totalPages - 1, safeListPage + 1))}
                  disabled={safeListPage >= totalPages - 1}
                  className="px-2 py-1 rounded border border-border disabled:opacity-40"
                >
                  Next
                </button>
              </div>
            )}
          </section>

          {/* Editor */}
          <section className="rounded-xl bg-panel border border-border shadow-studio">
            {!selectedBlueprint ? (
              <div className="p-10 text-center text-xs text-obsidian-muted font-mono">
                Pilih blueprint di daftar untuk mulai mengedit.
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-border/70">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <h2 className="font-cinzel text-xs font-bold uppercase tracking-wider text-obsidian-primary truncate">
                        {selectedBlueprint.name}
                      </h2>
                      <span className="text-[10px] font-mono text-amber-400">
                        v{selectedBlueprint.version}
                      </span>
                      {selectedBlueprint.is_active && (
                        <span className="px-1.5 py-0.5 rounded text-[9px] font-mono font-bold bg-emerald-500/15 text-emerald-400 border border-emerald-500/40">
                          AKTIF
                        </span>
                      )}
                    </div>
                    <div className="text-[10px] font-mono text-obsidian-muted mt-0.5 truncate">
                      {selectedBlueprint.slug}
                      {isLoadingDetail && " • memuat detail..."}
                    </div>
                  </div>

                  <div className="flex items-center gap-2">
                    <div className="flex rounded-lg overflow-hidden border border-border">
                      {(["narrative", "json"] as const).map((mode) => (
                        <button
                          key={mode}
                          type="button"
                          onClick={() => setEditorMode(mode)}
                          className={cn(
                            "px-3 py-1.5 text-[10px] font-mono font-bold transition-colors",
                            editorMode === mode
                              ? "bg-amber-500/15 text-amber-400"
                              : "bg-canvas text-obsidian-muted hover:text-obsidian-primary"
                          )}
                        >
                          {mode === "narrative" ? "NASKAH" : "JSON"}
                        </button>
                      ))}
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        const payload =
                          editorMode === "json"
                            ? draftContentJson
                            : draftPromptBlock;
                        copyToClipboard(payload, editorMode === "json" ? "JSON konten" : "Naskah");
                      }}
                      className="p-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 transition-colors"
                      title="Salin isi editor"
                    >
                      <Copy className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>

                <div className="p-4 space-y-4">
                  {/* Metadata */}
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div className="space-y-1.5">
                      <label className="text-[11px] font-mono text-obsidian-secondary">Nama</label>
                      <input
                        type="text"
                        value={draftName}
                        onChange={(e) => setDraftName(e.target.value)}
                        className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs focus:outline-none focus:border-amber-500 transition-colors"
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label className="text-[11px] font-mono text-obsidian-secondary">Tagline</label>
                      <input
                        type="text"
                        value={draftTagline}
                        onChange={(e) => setDraftTagline(e.target.value)}
                        className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs focus:outline-none focus:border-amber-500 transition-colors"
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label className="text-[11px] font-mono text-obsidian-secondary">
                        Status Kesiapan
                      </label>
                      <select
                        value={draftReadiness}
                        onChange={(e) => setDraftReadiness(e.target.value as ReadinessValue)}
                        className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono focus:outline-none focus:border-amber-500 transition-colors"
                      >
                        {READINESS_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>

                  <div className="space-y-1.5">
                    <label className="text-[11px] font-mono text-obsidian-secondary">Deskripsi</label>
                    <input
                      type="text"
                      value={draftDescription}
                      onChange={(e) => setDraftDescription(e.target.value)}
                      className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs focus:outline-none focus:border-amber-500 transition-colors"
                    />
                  </div>

                  {/* Content editor */}
                  {editorMode === "narrative" ? (
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between">
                        <label className="text-[11px] font-mono text-obsidian-secondary">
                          Isi / Konten Naskah (prompt block)
                        </label>
                        <span className="text-[10px] font-mono text-obsidian-muted">
                          {draftPromptBlock.length.toLocaleString("id-ID")} karakter
                        </span>
                      </div>
                      <textarea
                        value={draftPromptBlock}
                        onChange={(e) => setDraftPromptBlock(e.target.value)}
                        rows={20}
                        spellCheck={false}
                        placeholder="Tempelkan pembaruan naskah/konten blueprint di sini (Ctrl+V)..."
                        className="w-full px-3 py-2 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono leading-relaxed focus:outline-none focus:border-amber-500 transition-colors resize-y"
                      />
                      <p className="text-[10px] text-obsidian-muted">
                        Field terstruktur lain (pillars, quality_rubric, act_mandates) dipertahankan dan
                        dapat diedit lewat tab JSON.
                      </p>
                    </div>
                  ) : (
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between">
                        <label className="text-[11px] font-mono text-obsidian-secondary">
                          Konten Terstruktur (JSON, tanpa prompt_block)
                        </label>
                        <span className="text-[10px] font-mono text-obsidian-muted">
                          harus object valid
                        </span>
                      </div>
                      <textarea
                        value={draftContentJson}
                        onChange={(e) => setDraftContentJson(e.target.value)}
                        rows={20}
                        spellCheck={false}
                        className="w-full px-3 py-2 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono leading-relaxed focus:outline-none focus:border-amber-500 transition-colors resize-y"
                      />
                    </div>
                  )}

                  {/* SRT refs */}
                  <div className="space-y-1.5">
                    <label className="text-[11px] font-mono text-obsidian-secondary">
                      Rujukan Evaluasi .srt
                    </label>
                    <textarea
                      value={draftSrtText}
                      onChange={(e) => setDraftSrtText(e.target.value)}
                      rows={3}
                      spellCheck={false}
                      placeholder={"evaluations/master_v2.srt\narchive/run_042.srt | QC Run 42"}
                      className="w-full px-3 py-2 rounded-lg bg-canvas border border-border text-obsidian-primary text-xs font-mono focus:outline-none focus:border-amber-500 transition-colors resize-y"
                    />
                    <p className="text-[10px] text-obsidian-muted">
                      Satu rujukan per baris: <span className="font-mono">path.srt</span> atau{" "}
                      <span className="font-mono">path.srt | label</span>.
                    </p>
                    <button
                      type="button"
                      onClick={handleRecordEvaluation}
                      disabled={isSaving}
                      className="px-3 py-1.5 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary hover:text-amber-400 text-xs font-semibold transition-colors disabled:opacity-50"
                    >
                      Catat Evaluasi SRT (terapkan kesiapan saat ini)
                    </button>
                  </div>

                  {saveError && (
                    <div className="px-3 py-2 rounded-lg bg-rose-950/60 border border-rose-500/40 text-rose-200 text-xs">
                      {saveError}
                    </div>
                  )}

                  {/* Actions */}
                  <div className="flex items-center justify-end gap-3 pt-2 border-t border-border/60">
                    <button
                      type="button"
                      onClick={() => loadDraftsFromBlueprint(selectedBlueprint)}
                      className="px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-obsidian-secondary text-xs font-medium transition-colors"
                    >
                      Reset
                    </button>
                    {!selectedBlueprint.is_active && (
                      <button
                        type="button"
                        onClick={() => handleActivate(selectedBlueprint)}
                        disabled={activatingId === selectedBlueprint.id || draftReadiness === "draft"}
                        title={draftReadiness === "draft" ? "Blueprint draft tidak dapat diaktifkan — setel kesiapan ke Siap Pakai/Sempurna lalu simpan dulu" : undefined}
                        className="flex items-center gap-2 px-4 py-2 rounded-lg bg-canvas hover:bg-elevated border border-border text-amber-400 text-xs font-semibold transition-colors disabled:opacity-50"
                      >
                        {activatingId === selectedBlueprint.id ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Power className="w-3.5 h-3.5" />
                        )}
                        <span>Jadikan Aktif</span>
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={handleSave}
                      disabled={isSaving}
                      className="flex items-center gap-2 px-5 py-2 rounded-lg bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs shadow-glow transition-all disabled:opacity-50"
                    >
                      {isSaving ? (
                        <>
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                          <span>Menyimpan...</span>
                        </>
                      ) : (
                        <>
                          <Check className="w-3.5 h-3.5" />
                          <span>Save</span>
                        </>
                      )}
                    </button>
                  </div>
                </div>
              </>
            )}
          </section>
        </div>
      </div>
    </AppShell>
  );
}
