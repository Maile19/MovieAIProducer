"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "@/lib/api";
import {
  AlertCircle,
  Brain,
  CheckCircle,
  ChevronDown,
  Clapperboard,
  Clock,
  FileText,
  Link2,
  Loader2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Search,
  StickyNote,
  Upload,
  X,
} from "lucide-react";

type TrainingStatus = "training" | "queued" | "failed" | "idle";
type AgentTarget = "both" | "screenwriter" | "director";
type ItemType = "url" | "file" | "note";
type SourceTab = "url" | "file" | "note";

interface IsolatedStyle {
  style_key: string;
  code: string;
  name: string;
  category: string;
  description: string;
  style_family: string;
  kind?: string;
  stackable?: boolean;
  video_ingest?: boolean;
  accepted_extensions?: string[];
  url_count: number;
  file_count: number;
  notes_count: number;
  dataset_count: number;
  queued_count: number;
  processing_count: number;
  failed_count: number;
  kb_count?: number;
  trained_count: number;
  training_status: TrainingStatus;
  last_trained_at?: number | null;
  training_enabled?: boolean;
  use_enabled?: boolean;
}

interface DatasetItem {
  id: number;
  item_type: ItemType;
  style_key: string;
  title?: string | null;
  file_name?: string | null;
  normalized_url?: string | null;
  video_id?: string | null;
  content?: string | null;
  status: string;
  media_type?: string | null;
  duration_sec?: number | null;
  frame_count?: number | null;
  has_analysis?: boolean;
  director_status?: string | null;
  screenwriter_status?: string | null;
  error_message?: string | null;
  target_agents: string[];
  chunk_count?: number;
  created_at?: number;
}

interface StyleInput {
  url: string;
  max: number;
  urlTarget: AgentTarget;
  fileTarget: AgentTarget;
  noteTitle: string;
  noteContent: string;
  noteTarget: AgentTarget;
  tab: SourceTab;
  editingNoteId: number | null;
}

const FILTERS = [
  "Semua",
  "Cinema & Live-Action",
  "Animasi 2D/3D",
  "Special Genres",
  "Cinematic Techniques",
  "Ada Dataset",
] as const;

const DEFAULT_INPUT: StyleInput = {
  url: "",
  max: 10,
  urlTarget: "both",
  fileTarget: "both",
  noteTitle: "",
  noteContent: "",
  noteTarget: "both",
  tab: "url",
  editingNoteId: null,
};

const AGENT_TARGETS: { value: AgentTarget; label: string }[] = [
  { value: "both", label: "Both" },
  { value: "screenwriter", label: "Screenwriter" },
  { value: "director", label: "Director" },
];

const TARGET_LABEL: Record<AgentTarget, string[]> = {
  both: ["screenwriter", "director"],
  screenwriter: ["screenwriter"],
  director: ["director"],
};

const DOCUMENT_EXTENSIONS = [".pdf", ".txt", ".md", ".docx"];
const VIDEO_EXTENSIONS = [".mp4"];
const MAX_DOCUMENT_MB = 25;
const MAX_VIDEO_MB = 150;

function isVideoStyle(style: Pick<IsolatedStyle, "style_key" | "video_ingest">) {
  // Backend is the source of truth: every card sets video_ingest=true.
  // Default to true when the flag is absent so stale catalogs still accept .mp4.
  return style.video_ingest !== false;
}

function isVideoName(name: string | null | undefined) {
  const lower = (name || "").toLowerCase();
  return VIDEO_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

function formatClipDuration(seconds?: number | null) {
  if (!seconds || seconds <= 0) return null;
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60);
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

function statusClass(status: string) {
  const value = status.toLowerCase();
  if (["trained", "completed", "success"].includes(value)) {
    return "bg-emerald-950 text-emerald-400 border border-emerald-800";
  }
  if (["failed", "error"].includes(value)) {
    return "bg-rose-950 text-rose-400 border border-rose-800";
  }
  if (["processing", "queued", "training", "pending"].includes(value)) {
    return "bg-amber-950 text-amber-400 border border-amber-800";
  }
  return "bg-zinc-950 text-zinc-400 border border-zinc-800";
}

function StatusIcon({ status }: { status: string }) {
  const value = status.toLowerCase();
  if (["trained", "completed", "success"].includes(value)) return <CheckCircle className="w-3.5 h-3.5" />;
  if (["failed", "error"].includes(value)) return <AlertCircle className="w-3.5 h-3.5" />;
  if (["processing", "queued", "training", "pending"].includes(value)) {
    return <Loader2 className="w-3.5 h-3.5 animate-spin" />;
  }
  return <Clock className="w-3.5 h-3.5" />;
}

function ItemIcon({ type, fileName }: { type: ItemType; fileName?: string | null }) {
  if (type === "url") return <Link2 className="w-3.5 h-3.5 text-sky-400" />;
  if (type === "file") {
    if (isVideoName(fileName)) return <Clapperboard className="w-3.5 h-3.5 text-amber-400" />;
    return <FileText className="w-3.5 h-3.5 text-violet-400" />;
  }
  return <StickyNote className="w-3.5 h-3.5 text-amber-400" />;
}

function agentBadge(agents: string[]) {
  if (agents.includes("screenwriter") && agents.includes("director")) return "Both";
  if (agents.includes("screenwriter")) return "Writer";
  if (agents.includes("director")) return "Director";
  return "Both";
}

export default function SpecialGenreSettings() {
  const [styles, setStyles] = useState<IsolatedStyle[]>([]);
  const [datasets, setDatasets] = useState<Record<string, DatasetItem[]>>({});
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [inputs, setInputs] = useState<Record<string, StyleInput>>({});
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [uploading, setUploading] = useState<Record<string, number | null>>({});
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>("Semua");
  const [error, setError] = useState<string | null>(null);
  const [uploadError, setUploadError] = useState<{ styleKey: string; message: string } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const fetchStyles = useCallback(async () => {
    try {
      const res = await fetch("/api/v1/isolated-training/styles", { credentials: "include" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      // Map wire flags (enabled_train/enabled_use) to card state; missing = enabled.
      setStyles(
        (data.styles || []).map((entry: Record<string, unknown>) => ({
          ...entry,
          training_enabled: (entry.enabled_train as boolean | undefined) ?? true,
          use_enabled: (entry.enabled_use as boolean | undefined) ?? true,
        })),
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "Gagal memuat katalog style");
    } finally {
      setLoading(false);
    }
  }, []);

  const fetchDatasets = useCallback(async (styleKey: string) => {
    try {
      const res = await fetch(`/api/v1/isolated-training/${encodeURIComponent(styleKey)}/datasets`, { credentials: "include" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setDatasets((prev) => ({ ...prev, [styleKey]: data.items || [] }));
    } catch (e) {
      console.error(`Failed to load datasets for ${styleKey}`, e);
    }
  }, []);

  useEffect(() => {
    void fetchStyles();
  }, [fetchStyles]);

  useEffect(() => {
    const openKeys = Object.keys(expanded).filter((key) => expanded[key]);
    if (openKeys.length === 0) return;
    const interval = setInterval(() => {
      void fetchStyles();
      openKeys.forEach((key) => void fetchDatasets(key));
    }, 8000);
    return () => clearInterval(interval);
  }, [expanded, fetchStyles, fetchDatasets]);

  const visibleStyles = useMemo(() => {
    const query = search.trim().toLowerCase();
    return styles.filter((style) => {
      if (filter === "Ada Dataset" && (style.dataset_count || 0) <= 0) return false;
      if (filter !== "Semua" && filter !== "Ada Dataset" && style.category !== filter) return false;
      if (!query) return true;
      return (
        style.name.toLowerCase().includes(query) ||
        style.code.toLowerCase().includes(query) ||
        style.style_key.toLowerCase().includes(query)
      );
    });
  }, [styles, search, filter]);

  const getInput = (key: string): StyleInput => inputs[key] || DEFAULT_INPUT;

  const updateInput = (styleKey: string, patch: Partial<StyleInput>) => {
    setInputs((prev) => ({
      ...prev,
      [styleKey]: { ...(prev[styleKey] || DEFAULT_INPUT), ...patch },
    }));
  };

  const toggleStyle = async (styleKey: string) => {
    const next = !expanded[styleKey];
    setExpanded((prev) => ({ ...prev, [styleKey]: next }));
    if (next) await fetchDatasets(styleKey);
  };

  const refresh = async (styleKey: string) => {
    await Promise.all([fetchStyles(), fetchDatasets(styleKey)]);
  };

  const setBusyKey = (styleKey: string, value: boolean) => {
    setBusy((prev) => ({ ...prev, [styleKey]: value }));
  };

  const handleMessage = async (res: Response, fallback: string) => {
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || fallback);
    return data;
  };

  const handleAddUrl = async (styleKey: string) => {
    const input = getInput(styleKey);
    if (!input.url.trim()) return;
    setBusyKey(styleKey, true);
    setError(null);
    try {
      await handleMessage(
        await fetch(`/api/v1/isolated-training/${encodeURIComponent(styleKey)}/urls`, {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url: input.url.trim(),
            max_items: input.max,
            target_agents: TARGET_LABEL[input.urlTarget],
          }),
        }),
        "Gagal menambahkan URL",
      );
      updateInput(styleKey, { url: "" });
      setNotice("URL berhasil ditambahkan ke antrean style ini.");
      await refresh(styleKey);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Gagal menambahkan URL");
    } finally {
      setBusyKey(styleKey, false);
    }
  };

  const handleUpload = async (styleKey: string, file: File | null, videoIngest = false) => {
    if (!file) return;
    setUploadError(null);
    const lowerName = file.name.toLowerCase();
    const isVideo = isVideoName(file.name);
    if (isVideo && !videoIngest) {
      setUploadError({
        styleKey,
        message: "Upload .mp4 tidak tersedia untuk kartu ini.",
      });
      return;
    }
    const allowed = isVideo ? VIDEO_EXTENSIONS : DOCUMENT_EXTENSIONS;
    if (!allowed.some((ext) => lowerName.endsWith(ext))) {
      setUploadError({
        styleKey,
        message: isVideo
          ? "Format video tidak didukung. Gunakan .mp4."
          : "Format tidak didukung. Gunakan .pdf, .txt, .md, atau .docx.",
      });
      return;
    }
    const limitMb = isVideo ? MAX_VIDEO_MB : MAX_DOCUMENT_MB;
    if (file.size > limitMb * 1024 * 1024) {
      setUploadError({
        styleKey,
        message: `Ukuran ${isVideo ? "video" : "file"} melebihi batas ${limitMb} MB.`,
      });
      return;
    }
    const target = getInput(styleKey).fileTarget;
    const formData = new FormData();
    formData.append("file", file);
    formData.append("target_agents", TARGET_LABEL[target].join(","));
    setBusyKey(styleKey, true);
    setUploading((prev) => ({ ...prev, [styleKey]: 0 }));
    setError(null);
    try {
      await new Promise<void>((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.withCredentials = true;
        xhr.open("POST", `/api/v1/isolated-training/${encodeURIComponent(styleKey)}/files`);
        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable) {
            setUploading((prev) => ({
              ...prev,
              [styleKey]: Math.min(99, Math.round((event.loaded / event.total) * 100)),
            }));
          }
        };
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) resolve();
          else {
            let detail = `HTTP ${xhr.status}`;
            try {
              const parsed = JSON.parse(xhr.responseText);
              detail = parsed.detail || detail;
            } catch {
              // nginx returns HTML for proxy-level errors (e.g. 413)
              if (xhr.status === 413) {
                detail =
                  "File terlalu besar untuk server proxy. Maksimal 150 MB per klip video.";
              } else if (xhr.status === 401 || xhr.status === 403) {
                detail = "Sesi berakhir. Silakan login ulang lalu coba lagi.";
              }
            }
            reject(new Error(detail));
          }
        };
        xhr.onerror = () => reject(new Error("Gagal mengunggah file"));
        xhr.send(formData);
      });
      setNotice(
        isVideo
          ? `Video ${file.name} diterima. Analisis multimodal Muse berjalan; dataset masuk otomatis ke Dataset Terpadu setelah selesai.`
          : `File ${file.name} berhasil disimpan ke dataset style ini.`,
      );
      await refresh(styleKey);
    } catch (e) {
      setUploadError({
        styleKey,
        message: e instanceof Error ? e.message : "Gagal mengunggah file",
      });
    } finally {
      setUploading((prev) => ({ ...prev, [styleKey]: null }));
      setBusyKey(styleKey, false);
    }
  };

  const handleSaveNote = async (styleKey: string) => {
    const input = getInput(styleKey);
    if (!input.noteContent.trim()) return;
    const editingId = input.editingNoteId;
    setBusyKey(styleKey, true);
    setError(null);
    try {
      const body = JSON.stringify({
        title: input.noteTitle.trim() || "Catatan Manual",
        content: input.noteContent.trim(),
        target_agents: TARGET_LABEL[input.noteTarget],
      });
      await handleMessage(
        await fetch(
          editingId
            ? `/api/v1/isolated-training/${encodeURIComponent(styleKey)}/notes/${editingId}`
            : `/api/v1/isolated-training/${encodeURIComponent(styleKey)}/notes`,
          {
            method: editingId ? "PUT" : "POST",
            credentials: "include",
            headers: { "Content-Type": "application/json" },
            body,
          },
        ),
        "Gagal menyimpan catatan",
      );
      updateInput(styleKey, {
        noteTitle: "",
        noteContent: "",
        noteTarget: "both",
        editingNoteId: null,
      });
      setNotice(editingId ? "Catatan berhasil diperbarui." : "Catatan berhasil disimpan.");
      await refresh(styleKey);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Gagal menyimpan catatan");
    } finally {
      setBusyKey(styleKey, false);
    }
  };

  const handleEditNote = (styleKey: string, item: DatasetItem) => {
    const target = item.target_agents || ["screenwriter", "director"];
    const agent: AgentTarget =
      target.includes("screenwriter") && target.includes("director")
        ? "both"
        : target.includes("director")
          ? "director"
          : "screenwriter";
    updateInput(styleKey, {
      tab: "note",
      editingNoteId: item.id,
      noteTitle: item.title || "",
      noteContent: item.content || "",
      noteTarget: agent,
    });
  };

  const handleDelete = async (styleKey: string, item: DatasetItem) => {
    setBusyKey(styleKey, true);
    setError(null);
    try {
      await handleMessage(
        await fetch(
          `/api/v1/isolated-training/${encodeURIComponent(styleKey)}/${item.item_type}s/${item.id}`,
          { method: "DELETE", credentials: "include" },
        ),
        "Gagal menghapus item",
      );
      await refresh(styleKey);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Gagal menghapus item");
    } finally {
      setBusyKey(styleKey, false);
    }
  };

  const handleTrain = async (styleKey: string) => {
    setBusyKey(styleKey, true);
    setError(null);
    try {
      await handleMessage(
        await fetch(`/api/v1/isolated-training/${encodeURIComponent(styleKey)}/train`, {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        }),
        "Gagal menjalankan training",
      );
      setNotice("Training dual-agent dimulai untuk style ini.");
      await refresh(styleKey);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Gagal menjalankan training");
    } finally {
      setBusyKey(styleKey, false);
    }
  };

  const handleUsageToggle = async (
    styleKey: string,
    patch: { training_enabled?: boolean; use_enabled?: boolean },
  ) => {
    setBusyKey(styleKey, true);
    setError(null);
    try {
      await api.isolatedTraining.updateUsage(styleKey, {
        ...(patch.training_enabled !== undefined ? { enabled_train: patch.training_enabled } : {}),
        ...(patch.use_enabled !== undefined ? { enabled_use: patch.use_enabled } : {}),
      });
      setNotice("Status training/penggunaan diperbarui.");
      await refresh(styleKey);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Gagal mengubah status training/penggunaan");
    } finally {
      setBusyKey(styleKey, false);
    }
  };

  if (loading) {
    return <div className="p-4 text-zinc-400">Loading isolated training catalog...</div>;
  }

  return (
    <div className="space-y-6 mt-8">
      <div>
        <h2 className="text-xl font-bold text-white tracking-wide">
          Visual Style &amp; Genre Isolated Training
        </h2>
        <p className="text-sm text-zinc-400">
          Kelola URL YouTube, file naskah/PDF referensi, catatan manual, dan klip video .mp4
          untuk melatih Polya AI Screenwriter &amp; Director
          secara terisolasi per Visual Style dan Genre.
        </p>
      </div>

      <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
        <div className="relative w-full md:max-w-sm">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-zinc-500" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Cari style / kode (Fantasy, Anime, K-Drama, Roblox)..."
            className="w-full bg-zinc-950 border border-zinc-700 rounded-lg pl-9 pr-3 py-2 text-sm text-zinc-200 placeholder-zinc-500 focus:outline-none focus:border-amber-500"
          />
        </div>
        <div className="flex flex-wrap gap-2">
          {FILTERS.map((item) => (
            <button
              key={item}
              onClick={() => setFilter(item)}
              className={`px-3 py-1.5 rounded-lg text-xs font-medium border transition ${
                filter === item
                  ? "bg-amber-600 border-amber-500 text-white"
                  : "bg-zinc-950 border-zinc-800 text-zinc-400 hover:text-zinc-200 hover:border-zinc-700"
              }`}
            >
              {item}
            </button>
          ))}
        </div>
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-800 bg-rose-950/60 px-3 py-2 text-xs text-rose-300">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}
      {notice && !error && (
        <div className="flex items-center gap-2 rounded-lg border border-emerald-800 bg-emerald-950/40 px-3 py-2 text-xs text-emerald-300">
          <CheckCircle className="w-4 h-4 shrink-0" />
          <span>{notice}</span>
        </div>
      )}

      <div className="space-y-3">
        {visibleStyles.length === 0 ? (
          <div className="text-center py-10 text-zinc-600 text-sm border border-dashed border-zinc-800 rounded-xl">
            Tidak ada style atau genre yang cocok.
          </div>
        ) : (
          visibleStyles.map((style) => {
            const isOpen = Boolean(expanded[style.style_key]);
            const input = getInput(style.style_key);
            const queue = datasets[style.style_key] || [];
            const isBusy = Boolean(busy[style.style_key]);
            const progress = uploading[style.style_key];
            const videoIngest = isVideoStyle(style);
            const isTechniqueCard = style.kind === "cinematic_technique";
            const trainOn = style.training_enabled ?? true;
            const useOn = style.use_enabled ?? true;
            const statusLabel =
              style.training_status === "training"
                ? "Training"
                : style.training_status === "queued"
                  ? "Queued"
                  : style.training_status === "failed"
                    ? "Failed"
                    : "Idle";
            const readyCount = queue.filter((item) =>
              ["queued", "failed"].includes((item.status || "").toLowerCase()),
            ).length;

            return (
              <div
                key={style.style_key}
                className="bg-zinc-900 border border-zinc-800 rounded-xl overflow-hidden shadow-sm"
              >
                <button
                  onClick={() => void toggleStyle(style.style_key)}
                  className="w-full flex items-center justify-between gap-3 px-4 py-3 text-left hover:bg-zinc-900/80 transition"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-xs font-mono uppercase tracking-wider text-amber-500">
                        {style.code}
                      </span>
                      <span className="text-[10px] px-1.5 py-0.5 rounded border border-zinc-700 text-zinc-400">
                        {style.category}
                      </span>
                      {style.stackable && (
                        <span className="text-[10px] px-1.5 py-0.5 rounded border border-sky-800 bg-sky-950/60 text-sky-300">
                          Stackable
                        </span>
                      )}
                      <span
                        className={`flex items-center gap-1 text-[10px] px-1.5 py-0.5 rounded uppercase font-semibold ${statusClass(style.training_status)}`}
                      >
                        <StatusIcon status={style.training_status} />
                        {statusLabel}
                      </span>
                      {!trainOn && (
                        <span className="text-[10px] px-1.5 py-0.5 rounded border border-rose-800 bg-rose-950/60 text-rose-300 uppercase font-semibold">
                          Training OFF
                        </span>
                      )}
                      {!useOn && (
                        <span className="text-[10px] px-1.5 py-0.5 rounded border border-zinc-700 bg-zinc-950 text-zinc-400 uppercase font-semibold">
                          Use OFF
                        </span>
                      )}
                    </div>
                    <h3 className="text-base font-semibold text-white mt-1 truncate">{style.name}</h3>
                    <p className="text-[11px] text-zinc-500 mt-0.5">
                      URL: <span className="text-zinc-300">{style.url_count || 0}</span>
                      <span className="mx-1 text-zinc-600">•</span>
                      File: <span className="text-zinc-300">{style.file_count || 0}</span>
                      <span className="mx-1 text-zinc-600">•</span>
                      Catatan: <span className="text-zinc-300">{style.notes_count || 0}</span>
                      <span className="mx-1 text-zinc-600">•</span>
                      Trained: <span className="text-emerald-400">{style.trained_count || 0}</span>
                    </p>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <span className="hidden sm:flex items-center gap-1 text-xs text-zinc-400">
                      <Brain className="w-3.5 h-3.5 text-sky-400" />
                      <Clapperboard className="w-3.5 h-3.5 text-amber-400" />
                      Writer + Director
                    </span>
                    <ChevronDown
                      className={`w-4 h-4 text-zinc-500 transition-transform ${isOpen ? "rotate-180" : ""}`}
                    />
                  </div>
                </button>

                {isOpen && (
                  <div className="border-t border-zinc-800 px-4 py-4 space-y-4">
                    <div className="flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between">
                      <p className="text-xs text-zinc-400 line-clamp-2">
                        {style.description || "Style Knowledge Base siap digunakan."}
                      </p>
                      <span className="text-[11px] text-zinc-500 whitespace-nowrap">
                        🧠 Screenwriter + 🎬 Director
                      </span>
                    </div>

                    {isTechniqueCard && (
                      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-zinc-800 bg-zinc-950/60 px-3 py-2">
                        <span className="text-[11px] text-zinc-500 font-medium">Isolasi:</span>
                        <button
                          onClick={() =>
                            void handleUsageToggle(style.style_key, { training_enabled: !trainOn })
                          }
                          disabled={isBusy}
                          className={`px-2.5 py-1 rounded-md text-[11px] font-semibold border transition disabled:opacity-50 ${
                            trainOn
                              ? "border-emerald-800 bg-emerald-950/60 text-emerald-300"
                              : "border-rose-800 bg-rose-950/60 text-rose-300"
                          }`}
                        >
                          Training {trainOn ? "ON" : "OFF"}
                        </button>
                        <button
                          onClick={() =>
                            void handleUsageToggle(style.style_key, { use_enabled: !useOn })
                          }
                          disabled={isBusy}
                          className={`px-2.5 py-1 rounded-md text-[11px] font-semibold border transition disabled:opacity-50 ${
                            useOn
                              ? "border-emerald-800 bg-emerald-950/60 text-emerald-300"
                              : "border-zinc-700 bg-zinc-900 text-zinc-400"
                          }`}
                        >
                          Pakai {useOn ? "ON" : "OFF"}
                        </button>
                      </div>
                    )}

                    <div className="flex gap-1 border-b border-zinc-800">
                      {(
                        [
                          ["url", "🔗 URL YouTube"],
                          ["file", "📄 Upload File"],
                          ["note", "📝 Catatan Manual"],
                        ] as [SourceTab, string][]
                      ).map(([tab, label]) => (
                        <button
                          key={tab}
                          onClick={() => updateInput(style.style_key, { tab })}
                          className={`px-3 py-2 text-xs font-medium border-b-2 transition ${
                            input.tab === tab
                              ? "border-amber-500 text-amber-400"
                              : "border-transparent text-zinc-500 hover:text-zinc-300"
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                    </div>

                    {input.tab === "url" && (
                      <div className="space-y-2">
                        <input
                          type="text"
                          value={input.url}
                          disabled={!trainOn}
                          onChange={(e) => updateInput(style.style_key, { url: e.target.value })}
                          placeholder="URL Video, Playlist, atau Channel YouTube..."
                          className="w-full bg-zinc-950 border border-zinc-700 rounded-lg px-3 py-2 text-sm text-zinc-200 placeholder-zinc-500 focus:outline-none focus:border-amber-500 disabled:opacity-50"
                        />
                        <div className="flex flex-wrap gap-2">
                          <div className="flex items-center gap-1 bg-zinc-950 border border-zinc-700 rounded-lg px-2 py-1">
                            <span className="text-xs text-zinc-500">Max:</span>
                            <input
                              type="number"
                              min={1}
                              max={50}
                              value={input.max}
                              disabled={!trainOn}
                              onChange={(e) =>
                                updateInput(style.style_key, {
                                  max: Math.min(50, Math.max(1, parseInt(e.target.value) || 10)),
                                })
                              }
                              className="w-14 bg-transparent text-sm text-zinc-200 focus:outline-none disabled:opacity-50"
                            />
                          </div>
                          <select
                            value={input.urlTarget}
                            disabled={!trainOn}
                            onChange={(e) =>
                              updateInput(style.style_key, { urlTarget: e.target.value as AgentTarget })
                            }
                            className="bg-zinc-950 border border-zinc-700 rounded-lg px-2 py-1 text-xs text-zinc-300 focus:outline-none focus:border-amber-500 disabled:opacity-50"
                          >
                            {AGENT_TARGETS.map((item) => (
                              <option key={item.value} value={item.value}>
                                {item.label}
                              </option>
                            ))}
                          </select>
                          <button
                            disabled={isBusy || !trainOn || !input.url.trim()}
                            onClick={() => void handleAddUrl(style.style_key)}
                            className="flex-1 min-w-[110px] flex justify-center items-center gap-1.5 bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white rounded-lg px-3 py-2 text-sm font-medium transition"
                          >
                            {isBusy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
                            + Add URL
                          </button>
                        </div>
                      </div>
                    )}

                    {input.tab === "file" && (
                      <div className="space-y-2">
                        <label className="flex flex-col items-center justify-center gap-1 rounded-lg border border-dashed border-zinc-700 bg-zinc-950/60 px-3 py-5 text-center cursor-pointer hover:border-amber-600">
                          <Upload className="w-5 h-5 text-amber-400" />
                          <span className="text-xs text-zinc-300">
                            {videoIngest
                              ? "Pilih .pdf / .txt / .md / .docx — atau klip video .mp4"
                              : "Pilih file .pdf / .txt / .md / .docx"}
                          </span>
                          <span className="text-[10px] text-zinc-500">
                            {videoIngest
                              ? "Dokumen maks. 25 MB · Video .mp4 maks. 150 MB"
                              : "Maksimal 25 MB per file"}
                          </span>
                          {videoIngest && (
                            <span className="text-[10px] text-amber-500/80">
                              Video .mp4 dianalisis Muse (keyframe + audio) menjadi dataset
                              Screenwriter &amp; Director
                            </span>
                          )}
                          <input
                            type="file"
                            accept={
                              videoIngest
                                ? ".pdf,.txt,.md,.docx,.mp4,video/*"
                                : ".pdf,.txt,.md,.docx"
                            }
                            className="hidden"
                            disabled={isBusy || !trainOn}
                            onChange={(e) => {
                              void handleUpload(
                                style.style_key,
                                e.target.files?.[0] || null,
                                videoIngest,
                              );
                              e.target.value = "";
                            }}
                          />
                        </label>
                        {progress !== null && progress !== undefined && (
                          <div className="flex items-center gap-2 text-xs text-zinc-400">
                            <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            Mengunggah... {progress}%
                            <div className="flex-1 h-1.5 bg-zinc-800 rounded-full overflow-hidden">
                              <div
                                className="h-full bg-amber-500 transition-all"
                                style={{ width: `${Math.max(2, progress)}%` }}
                              />
                            </div>
                          </div>
                        )}
                        {uploadError?.styleKey === style.style_key && (
                          <div className="rounded-lg border border-rose-800 bg-rose-950/60 px-2 py-1.5 text-[11px] text-rose-300">
                            {uploadError.message}
                          </div>
                        )}
                        <div className="flex items-center gap-2">
                          <span className="text-[11px] text-zinc-500">Target agen:</span>
                          <select
                            value={input.fileTarget}
                            disabled={!trainOn}
                            onChange={(e) =>
                              updateInput(style.style_key, { fileTarget: e.target.value as AgentTarget })
                            }
                            className="bg-zinc-950 border border-zinc-700 rounded-lg px-2 py-1 text-xs text-zinc-300 focus:outline-none focus:border-amber-500 disabled:opacity-50"
                          >
                            {AGENT_TARGETS.map((item) => (
                              <option key={item.value} value={item.value}>
                                {item.label}
                              </option>
                            ))}
                          </select>
                        </div>
                      </div>
                    )}

                    {input.tab === "note" && (
                      <div className="space-y-2">
                        <input
                          type="text"
                          value={input.noteTitle}
                          disabled={!trainOn}
                          onChange={(e) => updateInput(style.style_key, { noteTitle: e.target.value })}
                          placeholder="Judul catatan singkat..."
                          className="w-full bg-zinc-950 border border-zinc-700 rounded-lg px-3 py-2 text-sm text-zinc-200 placeholder-zinc-500 focus:outline-none focus:border-amber-500 disabled:opacity-50"
                        />
                        <textarea
                          value={input.noteContent}
                          disabled={!trainOn}
                          onChange={(e) => updateInput(style.style_key, { noteContent: e.target.value })}
                          placeholder="Aturan dialog, larangan visual, pola hook, color grading, dll. (prioritas tinggi saat diinjeksikan)"
                          rows={3}
                          className="w-full bg-zinc-950 border border-zinc-700 rounded-lg px-3 py-2 text-sm text-zinc-200 placeholder-zinc-500 focus:outline-none focus:border-amber-500 resize-y disabled:opacity-50"
                        />
                        <div className="flex flex-wrap items-center gap-2">
                          <select
                            value={input.noteTarget}
                            disabled={!trainOn}
                            onChange={(e) =>
                              updateInput(style.style_key, { noteTarget: e.target.value as AgentTarget })
                            }
                            className="bg-zinc-950 border border-zinc-700 rounded-lg px-2 py-1.5 text-xs text-zinc-300 focus:outline-none focus:border-amber-500 disabled:opacity-50"
                          >
                            {AGENT_TARGETS.map((item) => (
                              <option key={item.value} value={item.value}>
                                {item.label}
                              </option>
                            ))}
                          </select>
                          <button
                            disabled={isBusy || !trainOn || !input.noteContent.trim()}
                            onClick={() => void handleSaveNote(style.style_key)}
                            className="flex-1 min-w-[120px] flex justify-center items-center gap-1.5 bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white rounded-lg px-3 py-2 text-sm font-medium transition"
                          >
                            {isBusy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
                            {input.editingNoteId ? "Simpan Perubahan" : "Simpan Catatan"}
                          </button>
                          {input.editingNoteId && (
                            <button
                              onClick={() =>
                                updateInput(style.style_key, {
                                  editingNoteId: null,
                                  noteTitle: "",
                                  noteContent: "",
                                })
                              }
                              className="px-2 py-1.5 text-xs text-zinc-400 hover:text-zinc-200"
                            >
                              Batal
                            </button>
                          )}
                        </div>
                      </div>
                    )}

                    <div className="space-y-2">
                      <div className="flex items-center justify-between">
                        <span className="text-xs text-zinc-500 font-medium">
                          Dataset Terpadu ({queue.length})
                        </span>
                        <span className="text-[10px] text-zinc-500">
                          KB records: {style.kb_count ?? style.trained_count ?? 0}
                        </span>
                      </div>
                      {queue.length === 0 ? (
                        <div className="text-center py-6 text-zinc-600 text-xs border border-dashed border-zinc-800 rounded-lg">
                          Belum ada URL, file, atau catatan pada style ini.
                        </div>
                      ) : (
                        <div className="space-y-2 max-h-72 overflow-y-auto pr-1">
                          {queue.map((item) => (
                            <div
                              key={`${item.item_type}-${item.id}`}
                              className="bg-zinc-950 border border-zinc-800 p-2.5 rounded-lg flex flex-col gap-1.5"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <span className="flex items-center gap-1.5 text-xs text-zinc-300 truncate max-w-[70%]">
                                  <ItemIcon type={item.item_type} fileName={item.file_name} />
                                  {item.file_name || item.title || item.video_id || item.normalized_url ||
                                    `Item ${item.id}`}
                                  {item.item_type === "file" && isVideoName(item.file_name) && (
                                    <span className="rounded bg-amber-950 text-amber-400 border border-amber-800 px-1 py-0.5 text-[9px] uppercase">
                                      mp4
                                    </span>
                                  )}
                                </span>
                                <span
                                  className={`flex items-center gap-1 text-[10px] px-1.5 py-0.5 rounded uppercase font-semibold ${statusClass(item.status)}`}
                                >
                                  <StatusIcon status={item.status} />
                                  {item.status}
                                </span>
                              </div>
                              <div className="flex items-center justify-between text-[11px] text-zinc-500 gap-2">
                                <span className="truncate min-w-0 flex-1">
                                  <span className="mr-2 rounded border border-zinc-700 px-1 py-0.5 text-[9px] uppercase">
                                    {agentBadge(item.target_agents || [])}
                                  </span>
                                  {item.error_message ||
                                    (item.item_type === "url"
                                      ? `Director: ${item.director_status || "-"} · Writer: ${item.screenwriter_status || "-"}`
                                      : item.item_type === "file" && isVideoName(item.file_name)
                                        ? [
                                            formatClipDuration(item.duration_sec)
                                              ? `⏱ ${formatClipDuration(item.duration_sec)}`
                                              : null,
                                            item.frame_count ? `${item.frame_count} frame` : null,
                                            item.has_analysis
                                              ? "analisis multimodal siap"
                                              : item.status === "processing"
                                                ? "Muse menganalisis…"
                                                : null,
                                            `${item.chunk_count || 0} chunk terindeks`,
                                          ]
                                            .filter(Boolean)
                                            .join(" · ")
                                        : `${item.chunk_count || 0} chunk terindeks`)}
                                </span>
                                <div className="flex items-center gap-1 shrink-0">
                                  {item.item_type === "note" && (
                                    <button
                                      onClick={() => handleEditNote(style.style_key, item)}
                                      disabled={isBusy}
                                      className="p-1 hover:text-amber-400 disabled:opacity-50"
                                      title="Edit catatan"
                                    >
                                      <Pencil className="w-3.5 h-3.5" />
                                    </button>
                                  )}
                                  <button
                                    onClick={() => void handleDelete(style.style_key, item)}
                                    disabled={isBusy}
                                    className="p-1 hover:text-rose-400 disabled:opacity-50"
                                    title="Hapus item"
                                  >
                                    <X className="w-4 h-4" />
                                  </button>
                                </div>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>

                    <button
                      onClick={() => void handleTrain(style.style_key)}
                      disabled={isBusy || !trainOn || readyCount === 0 || style.training_status === "training"}
                      className="w-full flex justify-center items-center gap-2 bg-zinc-800 hover:bg-zinc-700 disabled:opacity-50 text-zinc-100 rounded-lg px-3 py-2.5 text-sm font-medium transition"
                    >
                      {isBusy || style.training_status === "training" ? (
                        <RefreshCw className="w-4 h-4 animate-spin" />
                      ) : (
                        <Play className="w-4 h-4" />
                      )}
                      ▶ Jalankan Training Style Ini
                    </button>
                    {!trainOn && (
                      <p className="text-[11px] text-rose-400 text-center">
                        Training dimatikan — aktifkan toggle Training untuk menambah dataset &amp;
                        menjalankan training.
                      </p>
                    )}
                    {style.queued_count > 0 && (
                      <p className="text-[11px] text-amber-400 text-center">
                        {style.queued_count} item menunggu training
                        {style.processing_count > 0 ? ` · ${style.processing_count} diproses` : ""}
                      </p>
                    )}
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
    </div>
  );
}
