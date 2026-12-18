"use client";

import { useCallback, useEffect, useState } from "react";
import { ShieldAlert, ShieldCheck, Sparkles } from "lucide-react";
import { api, type CanonDriftFinding } from "@/lib/api";

/**
 * Canon & Preset Drift warning (Master Blueprint v6.1 isolation).
 *
 * Detects stored settings that disagree with the active treatment canon
 * (foreign preset treatment/gates, storyboard-default total mismatch,
 * unmapped bible prop owners) BEFORE the user runs Blueprint generation
 * or exports. One-click sanitize rewrites stored settings to the active
 * treatment canon via POST /projects/{id}/sanitize-canon.
 */
export default function CanonDriftBanner({ projectId }: { projectId: string }) {
  const [findings, setFindings] = useState<CanonDriftFinding[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await api.export.getCanonDrift(projectId);
      setFindings(res.findings ?? []);
    } catch {
      // Drift check is advisory: never break the scenes page over it.
      setFindings([]);
    }
  }, [projectId]);

  useEffect(() => {
    void load();
  }, [load]);

  if (!findings || findings.length === 0) {
    return null;
  }

  const hasConflict = findings.some((f) => f.severity === "conflict");

  const handleSanitize = async () => {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const res = await api.export.sanitizeCanon(projectId);
      const remaining = res.findings_after?.length ?? 0;
      setMessage(
        remaining === 0
          ? "Canon sanitized to the active treatment. No drift remaining."
          : `Sanitized; ${remaining} finding(s) remain above.`
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sanitize failed. Please retry.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      role="alert"
      className={`rounded-lg border p-3 space-y-2 ${
        hasConflict
          ? "border-rose-500/40 bg-rose-500/10"
          : "border-amber-500/40 bg-amber-500/10"
      }`}
    >
      <div className="flex flex-wrap items-center gap-2">
        {hasConflict ? (
          <ShieldAlert className="w-4 h-4 text-rose-400" />
        ) : (
          <ShieldAlert className="w-4 h-4 text-amber-400" />
        )}
        <span className="text-xs font-bold tracking-wide text-obsidian-primary">
          CANON &amp; PRESET DRIFT DETECTED
        </span>
        <span className="text-[11px] text-obsidian-muted">
          Stored preset/settings disagree with the active treatment canon. Exports
          already ship sanitized, but generation should run on a clean canon.
        </span>
        <button
          type="button"
          onClick={handleSanitize}
          disabled={busy}
          className="ml-auto flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-500/15 border border-amber-500/60 text-amber-300 text-xs font-semibold hover:bg-amber-500/25 disabled:opacity-50 transition-colors"
        >
          <Sparkles className="w-3.5 h-3.5" />
          <span>{busy ? "Sanitizing…" : "Sanitize to Active Project Canon"}</span>
        </button>
      </div>
      <ul className="list-disc pl-5 space-y-0.5">
        {findings.map((f, i) => (
          <li key={`${f.code}-${i}`} className="text-[11px] text-obsidian-secondary">
            <span className="font-semibold text-obsidian-primary">{f.code}</span>
            {" — "}
            {f.detail}
          </li>
        ))}
      </ul>
      {message && (
        <p className="flex items-center gap-1.5 text-[11px] text-emerald-300">
          <ShieldCheck className="w-3.5 h-3.5" /> {message}
        </p>
      )}
      {error && <p className="text-[11px] text-rose-300">{error}</p>}
    </div>
  );
}
