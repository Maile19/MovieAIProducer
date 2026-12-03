"use client";

import React, { useCallback, useEffect, useState } from "react";
import {
  api,
  AudioProviderInfo,
  CloudProviderInfo,
  ProvidersCatalog,
  VideoEngineCatalog,
} from "@/lib/api";
import { AlertTriangle, CheckCircle2, ExternalLink, Loader2, Save } from "lucide-react";

interface VideoAudioProvidersProps {
  onNotify?: (message: string, type?: "success" | "error") => void;
}

export default function VideoAudioProviders({ onNotify }: VideoAudioProvidersProps) {
  const [catalog, setCatalog] = useState<ProvidersCatalog | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [apiKeys, setApiKeys] = useState<Record<string, string>>({});
  const [baseUrls, setBaseUrls] = useState<Record<string, string>>({});
  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [audioForm, setAudioForm] = useState({
    base_url: "https://api.elevenlabs.io/v1",
    api_key: "",
    default_voice_id: "pNInz6obpgDQGcFmaJgB",
    default_model_id: "eleven_multilingual_v2",
  });

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const data = await api.settings.getProviders();
      setCatalog(data);
      const urls: Record<string, string> = {};
      Object.values(data).forEach((value) => {
        (value.providers || []).forEach((provider: CloudProviderInfo) => {
          urls[provider.key] = provider.base_url;
        });
      });
      setBaseUrls((prev) => ({ ...urls, ...prev }));
      const audio = (data.audio_providers as { elevenlabs?: AudioProviderInfo } | undefined)?.elevenlabs;
      if (audio) {
        setAudioForm((prev) => ({
          ...prev,
          base_url: audio.base_url || prev.base_url,
          default_voice_id: audio.extra_config?.default_voice_id || prev.default_voice_id,
          default_model_id: audio.extra_config?.default_model_id || prev.default_model_id,
        }));
      }
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : "Gagal memuat katalog provider");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const saveProvider = async (key: string, baseUrl: string, extraConfig?: Record<string, unknown>) => {
    const apiKey = apiKeys[key];
    if (!apiKey) {
      onNotify?.("API Key wajib diisi", "error");
      return;
    }
    setSavingKey(key);
    try {
      await api.settings.saveProvider(key, {
        api_key: apiKey,
        base_url_override: baseUrl,
        extra_config: extraConfig || {},
      });
      setApiKeys((prev) => ({ ...prev, [key]: "" }));
      onNotify?.(`Kredensial ${key} tersimpan`, "success");
      await load();
    } catch (error) {
      onNotify?.(error instanceof Error ? error.message : "Gagal menyimpan kredensial", "error");
    } finally {
      setSavingKey(null);
    }
  };

  const audio = (catalog?.audio_providers as { elevenlabs?: AudioProviderInfo } | undefined)?.elevenlabs;
  const engines = Object.entries(catalog || {}).filter(
    ([key, value]) => key !== "audio_providers" && Array.isArray((value as VideoEngineCatalog).providers)
  ) as Array<[string, VideoEngineCatalog]>;

  if (loading) {
    return (
      <div className="flex items-center gap-2 py-4 text-xs text-obsidian-muted">
        <Loader2 className="w-4 h-4 animate-spin" /> Memuat katalog provider...
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {loadError && (
        <div className="flex items-center gap-2 p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-xs text-red-300">
          <AlertTriangle className="w-4 h-4 shrink-0" /> {loadError}
          <button type="button" onClick={() => void load()} className="ml-auto underline">
            Coba lagi
          </button>
        </div>
      )}

      <div className="p-4 rounded-lg bg-canvas border border-border space-y-3">
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <div className="flex items-center gap-2">
            <h3 className="text-xs font-bold text-obsidian-primary">ElevenLabs Audio API</h3>
            <StatusBadge configured={Boolean(audio?.configured)} />
          </div>
          <a
            href={audio?.portal_url || "https://elevenlabs.io/app/settings/api-keys"}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 text-[10px] font-bold text-amber-400 hover:text-amber-300"
          >
            Ambil API Key <ExternalLink className="w-3 h-3" />
          </a>
        </div>
        {audio?.masked_api_key && (
          <p className="text-[10px] font-mono text-obsidian-muted">Tersimpan: {audio.masked_api_key}</p>
        )}
        <label className="block text-[10px] text-obsidian-muted font-mono">
          Base URL
          <input
            type="text"
            value={audioForm.base_url}
            onChange={(event) => setAudioForm({ ...audioForm, base_url: event.target.value })}
            className="mt-1 w-full px-3 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
          />
        </label>
        <label className="block text-[10px] text-obsidian-muted font-mono">
          API Key
          <input
            type="password"
            value={audioForm.api_key}
            onChange={(event) => setAudioForm({ ...audioForm, api_key: event.target.value })}
            placeholder="Masukkan API Key ElevenLabs"
            className="mt-1 w-full px-3 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
          />
        </label>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <label className="block text-[10px] text-obsidian-muted font-mono">
            Default Voice ID
            <input
              type="text"
              value={audioForm.default_voice_id}
              onChange={(event) => setAudioForm({ ...audioForm, default_voice_id: event.target.value })}
              className="mt-1 w-full px-3 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
            />
          </label>
          <label className="block text-[10px] text-obsidian-muted font-mono">
            Model ID
            <select
              value={audioForm.default_model_id}
              onChange={(event) => setAudioForm({ ...audioForm, default_model_id: event.target.value })}
              className="mt-1 w-full px-3 py-1.5 rounded-lg bg-panel border border-border text-xs font-mono text-obsidian-primary"
            >
              <option value="eleven_multilingual_v2">eleven_multilingual_v2</option>
              <option value="eleven_turbo_v2_5">eleven_turbo_v2_5</option>
            </select>
          </label>
        </div>
        <button
          type="button"
          disabled={savingKey === "elevenlabs" || !audioForm.api_key}
          onClick={() =>
            void saveProvider("elevenlabs", audioForm.base_url, {
              default_voice_id: audioForm.default_voice_id,
              default_model_id: audioForm.default_model_id,
            })
          }
          className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-xs disabled:opacity-40"
        >
          {savingKey === "elevenlabs" ? <Loader2 className="w-3 h-3 animate-spin" /> : <Save className="w-3 h-3" />}
          Save
        </button>
      </div>

      {engines.map(([engineKey, engine]) => {
        const ordered = [...engine.providers].sort((a, b) => {
          if (a.tier !== b.tier) return a.tier === "official" ? -1 : 1;
          return a.estimated_cost_per_10s - b.estimated_cost_per_10s;
        });
        const displayed = [
          ...ordered.filter((provider) => provider.tier === "official"),
          ...ordered.filter((provider) => provider.tier === "aggregator").slice(0, 3),
        ];
        return (
          <div key={engineKey} className="space-y-3 p-4 rounded-lg bg-canvas border border-border">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <h3 className="text-xs font-bold text-obsidian-primary">{engine.name}</h3>
              <span className="text-[10px] font-mono text-obsidian-muted">
                Rekomendasi: {engine.best_recommendation || "-"}
              </span>
            </div>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-2">
              {displayed.map((provider) => (
                <div key={provider.key} className="p-3 rounded-lg bg-panel border border-border space-y-2">
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <div className="flex items-center gap-1.5">
                      <span className="text-[11px] font-bold text-obsidian-primary">{provider.name}</span>
                      <span
                        className={`text-[8px] font-mono px-1.5 py-0.5 rounded border ${
                          provider.tier === "official"
                            ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
                            : "bg-blue-500/10 text-blue-400 border-blue-500/30"
                        }`}
                      >
                        {provider.tier === "official" ? "OFFICIAL" : "AGGREGATOR"}
                      </span>
                      {provider.discount_badge && (
                        <span className="text-[8px] font-mono px-1.5 py-0.5 rounded border bg-amber-500/10 text-amber-400 border-amber-500/30">
                          {provider.discount_badge}
                        </span>
                      )}
                      {engine.best_recommendation === provider.key && (
                        <span className="text-[8px] font-mono px-1.5 py-0.5 rounded border bg-violet-500/10 text-violet-400 border-violet-500/30">
                          BEST
                        </span>
                      )}
                    </div>
                    <StatusBadge configured={provider.configured} />
                  </div>
                  {provider.masked_api_key && (
                    <p className="text-[10px] font-mono text-obsidian-muted">{provider.masked_api_key}</p>
                  )}
                  <input
                    type="text"
                    value={baseUrls[provider.key] ?? provider.base_url}
                    onChange={(event) =>
                      setBaseUrls((prev) => ({ ...prev, [provider.key]: event.target.value }))
                    }
                    className="w-full px-3 py-1.5 rounded-lg bg-canvas border border-border text-xs font-mono text-obsidian-primary"
                  />
                  <div className="flex gap-2">
                    <input
                      type="password"
                      value={apiKeys[provider.key] || ""}
                      onChange={(event) =>
                        setApiKeys((prev) => ({ ...prev, [provider.key]: event.target.value }))
                      }
                      placeholder="API Key"
                      className="flex-1 min-w-0 px-3 py-1.5 rounded-lg bg-canvas border border-border text-xs font-mono text-obsidian-primary"
                    />
                    <a
                      href={provider.portal_url}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 px-2 py-1.5 rounded bg-canvas border border-border text-[10px] text-amber-400 hover:text-amber-300"
                    >
                      Ambil API Key <ExternalLink className="w-3 h-3" />
                    </a>
                  </div>
                  <div className="flex items-center justify-between">
                    <span className="text-[9px] font-mono text-obsidian-muted">
                      ~${provider.estimated_cost_per_10s.toFixed(2)} / 10s
                    </span>
                    <button
                      type="button"
                      disabled={savingKey === provider.key || !apiKeys[provider.key]}
                      onClick={() =>
                        void saveProvider(provider.key, baseUrls[provider.key] ?? provider.base_url)
                      }
                      className="inline-flex items-center gap-1 px-3 py-1.5 rounded bg-amber-500 hover:bg-amber-600 text-canvas font-bold text-[10px] disabled:opacity-40"
                    >
                      {savingKey === provider.key ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <Save className="w-3 h-3" />
                      )}
                      Save
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function StatusBadge({ configured }: { configured: boolean }) {
  return (
    <span
      className={`inline-flex items-center gap-1 text-[9px] font-mono px-1.5 py-0.5 rounded border ${
        configured
          ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
          : "bg-amber-500/10 text-amber-400 border-amber-500/30"
      }`}
    >
      {configured ? <CheckCircle2 className="w-3 h-3" /> : <AlertTriangle className="w-3 h-3" />}
      {configured ? "Configured" : "Belum Diisi"}
    </span>
  );
}
