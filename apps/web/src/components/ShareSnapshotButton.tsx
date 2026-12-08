"use client";

import { useRef, useState } from "react";
import { Bookmark, Check, Globe, Lock, X } from "lucide-react";
import { useDismissible } from "../hooks/useDismissible";
import { apiFetch } from "../lib/auth-client";
import { CreateSnapshotResponse, readApiJson } from "./types";

interface ShareSnapshotButtonProps {
  sessionId: string;
  disabled?: boolean;
}

export function ShareSnapshotButton({
  sessionId,
  disabled = false,
}: ShareSnapshotButtonProps) {
  const [dialogOpen, setDialogOpen] = useState(false);
  const [isPublic, setIsPublic] = useState(false);
  const [ackRedaction, setAckRedaction] = useState(false);
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useDismissible(dialogOpen, () => setDialogOpen(false), containerRef);

  const handleSave = async () => {
    if (isPublic && !ackRedaction) {
      setError("Confirm public snapshot visibility before generating a shareable token URL.");
      return;
    }
    setError(null);
    setSaving(true);
    try {
      const res = await apiFetch(`/api/sessions/${sessionId}/snapshot`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          is_public: isPublic,
          acknowledge_redaction: ackRedaction || !isPublic,
        }),
      });
      const created = await readApiJson<CreateSnapshotResponse>(res, "Failed to save snapshot.");
      let canonicalUrl = created.share_url;
      if (typeof window !== "undefined") {
        try {
          const parsed = new URL(created.share_url);
          canonicalUrl = `${window.location.origin}/s/${created.snapshot_id}${parsed.search}`;
        } catch {
          canonicalUrl = `${window.location.origin}/s/${created.snapshot_id}`;
        }
      }
      try {
        await navigator.clipboard.writeText(canonicalUrl);
      } catch {
        // Ignore clipboard denial on HTTP/headless contexts
      }
      setCopied(true);
      setDialogOpen(false);
      setTimeout(() => setCopied(false), 3000);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save snapshot.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div ref={containerRef} className="relative">
      <button
        type="button"
        disabled={disabled || saving}
        aria-expanded={dialogOpen}
        aria-haspopup="dialog"
        onClick={() => {
          setError(null);
          setDialogOpen((v) => !v);
        }}
        title={error || "Save snapshot archive (private by default, or generate share link)"}
        className={`inline-flex h-7 items-center gap-1.5 rounded-md border px-2 text-[13px] font-medium transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
          error
            ? "border-[#DC2626]/40 bg-[#FEF2F2] text-[#DC2626]"
            : copied
            ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
            : dialogOpen
            ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
            : "border-transparent text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
        } disabled:cursor-not-allowed disabled:opacity-50`}
      >
        {copied ? (
          <>
            <Check className="h-4 w-4 text-[#0E7490]" />
            <span>Copied</span>
          </>
        ) : (
          <>
            <Bookmark className={`h-4 w-4 ${saving ? "animate-pulse text-[#0891B2]" : ""}`} />
            <span className="hidden sm:inline">{saving ? "Saving..." : "Snapshot"}</span>
          </>
        )}
      </button>

      {dialogOpen && (
        <div className="absolute right-0 top-9 z-50 w-80 rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-4 shadow-sm">
          <div className="mb-2 flex items-center justify-between">
            <h4 className="text-xs font-semibold text-[#18181B]">Save Runtime Snapshot</h4>
            <button
              type="button"
              onClick={() => setDialogOpen(false)}
              className="rounded p-0.5 text-[#52525B] hover:text-[#18181B]"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>

          <div className="space-y-2 text-[11px]">
            <label className="flex cursor-pointer items-start gap-2 rounded border border-[#E4E4E7] p-2 hover:border-[#0891B2]">
              <input
                type="radio"
                name="snap-visibility"
                checked={!isPublic}
                onChange={() => {
                  setIsPublic(false);
                  setError(null);
                }}
                className="mt-0.5"
              />
              <div>
                <div className="flex items-center gap-1 font-medium text-[#18181B]">
                  <Lock className="h-3 w-3 text-[#0891B2]" />
                  <span>Private (Owner Only)</span>
                </div>
                <p className="text-[10.5px] text-[#52525B]">
                  Accessible only when signed in with your BranchBox account.
                </p>
              </div>
            </label>

            <label className="flex cursor-pointer items-start gap-2 rounded border border-[#E4E4E7] p-2 hover:border-[#0891B2]">
              <input
                type="radio"
                name="snap-visibility"
                checked={isPublic}
                onChange={() => {
                  setIsPublic(true);
                  setError(null);
                }}
                className="mt-0.5"
              />
              <div>
                <div className="flex items-center gap-1 font-medium text-[#18181B]">
                  <Globe className="h-3 w-3 text-[#0891B2]" />
                  <span>Public Share Link (with capability token)</span>
                </div>
                <p className="text-[10.5px] text-[#52525B]">
                  Anyone with the link can inspect the snapshot. Tokens &amp; sensitive fields are automatically redacted.
                </p>
              </div>
            </label>

            {isPublic && (
              <label className="flex cursor-pointer items-start gap-2 rounded border border-[#D97706]/30 bg-[#FFFBEB] p-2 text-[10.5px] text-[#92400E]">
                <input
                  type="checkbox"
                  checked={ackRedaction}
                  onChange={(e) => setAckRedaction(e.target.checked)}
                  className="mt-0.5"
                />
                <span>
                  I understand this creates a shareable capability URL and that non-secret captured payloads remain readable to recipients.
                </span>
              </label>
            )}

            {error && (
              <p className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-2 py-1 text-[10.5px] text-[#B91C1C]">
                {error}
              </p>
            )}

            <button
              type="button"
              disabled={saving}
              onClick={() => void handleSave()}
              className="mt-1 w-full rounded bg-[#0891B2] px-3 py-1.5 text-xs font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
            >
              {saving ? "Saving & Copying..." : isPublic ? "Create Public Share Link" : "Save Private Snapshot"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
