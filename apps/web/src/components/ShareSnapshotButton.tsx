"use client";

import { useState } from "react";
import { Check, Share2 } from "lucide-react";
import { CreateSnapshotResponse, getApiHttpBase } from "./types";

interface ShareSnapshotButtonProps {
  sessionId: string;
  disabled?: boolean;
}

export function ShareSnapshotButton({
  sessionId,
  disabled = false,
}: ShareSnapshotButtonProps) {
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleShare = async () => {
    setError(null);
    setSaving(true);
    try {
      const res = await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/snapshot`, {
        method: "POST",
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || "Failed to save snapshot.");
      }
      const created = data as CreateSnapshotResponse;
      const canonicalUrl =
        typeof window !== "undefined"
          ? `${window.location.origin}/s/${created.snapshot_id}`
          : created.share_url;
      try {
        await navigator.clipboard.writeText(canonicalUrl);
      } catch {
        // Fallback if clipboard permissions are blocked in headless/non-HTTPS contexts
      }
      setCopied(true);
      setTimeout(() => setCopied(false), 3000);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save snapshot.");
      setTimeout(() => setError(null), 3500);
    } finally {
      setSaving(false);
    }
  };

  return (
    <button
      type="button"
      disabled={disabled || saving}
      onClick={() => void handleShare()}
      title={error || "Save permanent read-only snapshot link to clipboard"}
      className={`inline-flex h-8 items-center gap-1.5 rounded border px-2.5 text-xs font-medium transition-colors ${
        error
          ? "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]"
          : copied
          ? "border-[#0891B2] bg-[#0891B2] text-[#FFFFFF]"
          : "border-[#E4E4E7] bg-[#FFFFFF] text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
      } disabled:cursor-not-allowed disabled:opacity-50`}
    >
      {copied ? (
        <>
          <Check className="h-3.5 w-3.5" />
          <span>Link Copied</span>
        </>
      ) : (
        <>
          <Share2 className={`h-3.5 w-3.5 ${saving ? "animate-pulse text-[#0891B2]" : "text-[#0891B2]"}`} />
          <span className="hidden sm:inline">
            {saving ? "Saving..." : error ? "Share Failed" : "Share Snapshot"}
          </span>
        </>
      )}
    </button>
  );
}
