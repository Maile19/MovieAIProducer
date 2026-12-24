"use client";

import React, { useCallback, useEffect, useState } from "react";

export interface WorkerAccount {
  worker_id: string;
  provider: string;
  proxy_url?: string | null;
  status: string;
  cooldown_until?: string | null;
  daily_quota_used: number;
  last_used_at?: string | null;
}

export function WorkerPoolStatusBar() {
  const [workers, setWorkers] = useState<WorkerAccount[]>([]);
  const [loading, setLoading] = useState(false);
  const [showUpsert, setShowUpsert] = useState(false);
  const [workerId, setWorkerId] = useState("flow_acc_06");
  const [provider, setProvider] = useState("google_flow");
  const [proxyUrl, setProxyUrl] = useState("");
  const [status, setStatus] = useState("IDLE");
  const [message, setMessage] = useState<string | null>(null);

  const fetchWorkers = useCallback(async () => {
    try {
      const res = await fetch("/api/v1/workers", { cache: "no-store", credentials: "include" });
      if (res.ok) {
        const data = await res.json();
        setWorkers(data.workers || []);
      }
    } catch {
      // ignore transient poll error
    }
  }, []);

  useEffect(() => {
    fetchWorkers();
    const timer = setInterval(fetchWorkers, 10000);
    return () => clearInterval(timer);
  }, [fetchWorkers]);

  const handleRecoverLeases = async () => {
    setLoading(true);
    try {
      const res = await fetch("/api/v1/workers/recover-leases", { method: "POST", credentials: "include" });
      if (res.ok) {
        const data = await res.json();
        setMessage(`Recovered ${data.recovered_segments} expired leases.`);
        await fetchWorkers();
      }
    } finally {
      setLoading(false);
    }
  };

  const handleUpsertWorker = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    try {
      const res = await fetch("/api/v1/workers/upsert", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          worker_id: workerId.trim(),
          provider,
          proxy_url: proxyUrl.trim() || null,
          status,
        }),
      });
      if (res.ok) {
        setShowUpsert(false);
        setMessage(`Saved worker ${workerId}.`);
        await fetchWorkers();
      }
    } finally {
      setLoading(false);
    }
  };

  const badgeClass = (st: string) => {
    if (st === "IDLE") return "bg-emerald-500/20 text-emerald-300 border-emerald-500/40";
    if (st === "BUSY") return "bg-amber-500/20 text-amber-300 border-amber-500/40";
    if (st === "COOLDOWN") return "bg-rose-500/20 text-rose-300 border-rose-500/40";
    return "bg-zinc-700/40 text-zinc-300 border-zinc-600";
  };

  return (
    <div className="rounded-xl border border-zinc-800 bg-zinc-950/80 p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-sm font-semibold text-zinc-100">
            Worker Pool Status ({workers.length} Accounts)
          </h4>
          <p className="text-xs text-zinc-400">
            Round-Robin atomic lease pool (Google Flow / Magi 2 / Seedance 2.5)
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={handleRecoverLeases}
            disabled={loading}
            className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-xs font-medium text-zinc-200 hover:bg-zinc-800 disabled:opacity-50"
          >
            Recover Leases
          </button>
          <button
            type="button"
            onClick={() => setShowUpsert((v) => !v)}
            className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500"
          >
            + Tambah / Edit Worker
          </button>
        </div>
      </div>

      {message && (
        <div className="text-xs text-emerald-300 bg-emerald-950/40 border border-emerald-800/50 rounded-md px-3 py-1.5">
          {message}
        </div>
      )}

      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2">
        {workers.map((w) => (
          <div
            key={w.worker_id}
            className="rounded-lg border border-zinc-800 bg-zinc-900/70 p-2.5 flex flex-col gap-1"
          >
            <div className="flex items-center justify-between">
              <span className="text-xs font-mono font-semibold text-zinc-100">
                {w.worker_id}
              </span>
              <span
                className={`text-[10px] px-1.5 py-0.5 rounded border font-medium ${badgeClass(
                  w.status
                )}`}
              >
                {w.status}
              </span>
            </div>
            <div className="text-[11px] text-zinc-400 flex justify-between">
              <span>{w.provider}</span>
              <span>Quota: {w.daily_quota_used}</span>
            </div>
          </div>
        ))}
      </div>

      {showUpsert && (
        <form
          onSubmit={handleUpsertWorker}
          className="grid grid-cols-1 sm:grid-cols-5 gap-2 pt-2 border-t border-zinc-800"
        >
          <input
            value={workerId}
            onChange={(e) => setWorkerId(e.target.value)}
            placeholder="flow_acc_06"
            className="rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-100"
            required
          />
          <select
            value={provider}
            onChange={(e) => setProvider(e.target.value)}
            className="rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-100"
          >
            <option value="google_flow">google_flow</option>
            <option value="magi_2">magi_2</option>
            <option value="seedance_2_5">seedance_2_5</option>
          </select>
          <input
            value={proxyUrl}
            onChange={(e) => setProxyUrl(e.target.value)}
            placeholder="socks5://127.0.0.1:10808 (optional)"
            className="rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-100"
          />
          <select
            value={status}
            onChange={(e) => setStatus(e.target.value)}
            className="rounded-lg border border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-xs text-zinc-100"
          >
            <option value="IDLE">IDLE</option>
            <option value="COOLDOWN">COOLDOWN</option>
            <option value="DISABLED">DISABLED</option>
          </select>
          <button
            type="submit"
            disabled={loading}
            className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            Save Worker
          </button>
        </form>
      )}
    </div>
  );
}
