'use client';

import React, { useCallback, useEffect, useState } from 'react';

export interface VideoPortalItem {
  id: string;
  name: string;
  url: string;
  note?: string | null;
}

export const VIDEO_PORTALS_UPDATED_EVENT = 'movieai:video-portals-updated';

function emitVideoPortalsUpdated(projectId: string, portals: VideoPortalItem[]) {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(
    new CustomEvent(VIDEO_PORTALS_UPDATED_EVENT, {
      detail: { projectId, portals },
    })
  );
}

function normalizeUrl(raw: string): string {
  const clean = raw.trim();
  if (!clean) return clean;
  if (clean.startsWith('http://') || clean.startsWith('https://')) return clean;
  return `https://${clean}`;
}

export interface FreeGenerateVideoPortalsProps {
  projectId: string;
  defaultOpen?: boolean;
  className?: string;
}

export default function FreeGenerateVideoPortals({
  projectId,
  defaultOpen = false,
  className = '',
}: FreeGenerateVideoPortalsProps) {
  const [isOpen, setIsOpen] = useState<boolean>(defaultOpen);
  const [portals, setPortals] = useState<VideoPortalItem[]>([]);
  const [isLoading, setIsLoading] = useState<boolean>(false);
  const [isSaving, setIsSaving] = useState<boolean>(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [newName, setNewName] = useState('');
  const [newUrl, setNewUrl] = useState('');
  const [newNote, setNewNote] = useState('');

  const loadPortals = useCallback(async () => {
    if (!projectId) return;
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch(`/api/v1/projects/${projectId}/video-portals`, {
        credentials: 'include',
        headers: { Accept: 'application/json' },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json()) as { portals?: VideoPortalItem[] };
      setPortals(Array.isArray(data?.portals) ? data.portals : []);
    } catch {
      setError('Gagal memuat portal video.');
    } finally {
      setIsLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    if (!projectId) return;
    let isMounted = true;

    void loadPortals();

    const handleSync = (ev: Event) => {
      const detail = (ev as CustomEvent<{ projectId?: string; portals?: VideoPortalItem[] }>).detail;
      if (detail?.projectId === projectId && Array.isArray(detail.portals) && isMounted) {
        setPortals(detail.portals);
      }
    };

    window.addEventListener(VIDEO_PORTALS_UPDATED_EVENT, handleSync);
    return () => {
      isMounted = false;
      window.removeEventListener(VIDEO_PORTALS_UPDATED_EVENT, handleSync);
    };
  }, [projectId, loadPortals]);

  const handleAddPortal = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isSaving) return;
    const name = newName.trim();
    const url = normalizeUrl(newUrl);
    if (!name || !url) {
      setError('Nama dan URL portal wajib diisi.');
      return;
    }

    setIsSaving(true);
    setError(null);
    try {
      const res = await fetch(`/api/v1/projects/${projectId}/video-portals`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, url, note: newNote.trim() || null }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json()) as { portal?: VideoPortalItem };
      if (data?.portal) {
        const next = [...portals, data.portal];
        setPortals(next);
        emitVideoPortalsUpdated(projectId, next);
      }
      setNewName('');
      setNewUrl('');
      setNewNote('');
    } catch {
      setError('Gagal menyimpan portal video. Coba lagi.');
    } finally {
      setIsSaving(false);
    }
  };

  const handleDeletePortal = async (id: string) => {
    if (deletingId) return;
    setDeletingId(id);
    setError(null);
    try {
      const res = await fetch(`/api/v1/projects/${projectId}/video-portals/${id}`, {
        method: 'DELETE',
        credentials: 'include',
        headers: { Accept: 'application/json' },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const next = portals.filter((item) => item.id !== id);
      setPortals(next);
      emitVideoPortalsUpdated(projectId, next);
    } catch {
      setError('Gagal menghapus portal video.');
    } finally {
      setDeletingId(null);
    }
  };

  if (!projectId) return null;

  return (
    <div className={`rounded-lg border border-slate-800 bg-[#070a12] font-mono ${className}`.trim()}>
      <button
        type="button"
        onClick={() => setIsOpen((o) => !o)}
        className="flex w-full items-center justify-between gap-2 rounded-lg px-3 py-2.5 text-left text-xs font-bold text-cyan-400 transition hover:bg-slate-900/60"
      >
        <span>🎬 Free Generate Video Portals ({portals.length} tersimpan)</span>
        <span className="shrink-0 text-slate-400">{isOpen ? '▲ Tutup' : '▼ Buka'}</span>
      </button>

      {isOpen && (
        <div className="space-y-3 border-t border-slate-800 p-3">
          {/* Daftar Link Tersimpan */}
          <div className="space-y-2">
            {isLoading && portals.length === 0 && (
              <p className="px-1 py-1 text-[10px] text-slate-500">Memuat portal video...</p>
            )}
            {!isLoading && portals.length === 0 && (
              <p className="px-1 py-1 text-[10px] text-slate-500">
                Belum ada portal video. Tambahkan link generator video gratis di bawah.
              </p>
            )}
            {portals.map((item) => (
              <div
                key={item.id}
                className="flex items-center justify-between gap-2 rounded border border-slate-800 bg-[#111827] px-2.5 py-2"
              >
                <div className="min-w-0 flex-1">
                  <p className="truncate text-xs font-semibold text-slate-100">{item.name}</p>
                  {item.note && <p className="truncate text-[10px] text-slate-400">{item.note}</p>}
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <a
                    href={item.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="rounded border border-cyan-500/40 bg-cyan-500/20 px-2.5 py-1 text-[10px] font-bold text-cyan-300 transition hover:bg-cyan-500/30"
                  >
                    Buka ↗
                  </a>
                  <button
                    type="button"
                    onClick={() => handleDeletePortal(item.id)}
                    disabled={deletingId === item.id}
                    className="rounded border border-rose-500/30 px-2 py-1 text-[10px] text-rose-400 transition hover:bg-rose-500/10 disabled:opacity-50"
                    title="Hapus link"
                  >
                    {deletingId === item.id ? '...' : '✕'}
                  </button>
                </div>
              </div>
            ))}
          </div>

          {error && (
            <p role="alert" className="text-[10px] font-semibold text-rose-400">
              {error}
            </p>
          )}

          {/* Form Tambah Link Free Generate Baru */}
          <form onSubmit={handleAddPortal} className="space-y-2 border-t border-slate-800 pt-2.5">
            <p className="text-[10px] font-semibold uppercase text-slate-400">
              + Tambah Video Portal Free Generate
            </p>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <input
                type="text"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="Nama Portal (cth: Google Vids / MAGI-2 / Kling)"
                className="min-w-0 rounded border border-slate-700 bg-[#0b101b] px-2.5 py-1.5 text-xs text-slate-200 focus:border-cyan-400 focus:outline-none"
              />
              <input
                type="text"
                inputMode="url"
                value={newUrl}
                onChange={(e) => setNewUrl(e.target.value)}
                placeholder="https://..."
                className="min-w-0 rounded border border-slate-700 bg-[#0b101b] px-2.5 py-1.5 text-xs text-slate-200 focus:border-cyan-400 focus:outline-none"
              />
            </div>
            <div className="flex flex-col gap-2 sm:flex-row">
              <input
                type="text"
                value={newNote}
                onChange={(e) => setNewNote(e.target.value)}
                placeholder="Catatan kuota gratis (opsional)"
                className="min-w-0 flex-1 rounded border border-slate-700 bg-[#0b101b] px-2.5 py-1.5 text-xs text-slate-200 focus:border-cyan-400 focus:outline-none"
              />
              <button
                type="submit"
                disabled={isSaving}
                className="shrink-0 rounded bg-cyan-500 px-3 py-1.5 text-xs font-bold text-slate-950 transition hover:bg-cyan-400 disabled:opacity-60"
              >
                {isSaving ? 'Menyimpan...' : 'Simpan Link'}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
