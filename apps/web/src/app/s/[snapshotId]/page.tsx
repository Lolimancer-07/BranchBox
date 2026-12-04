"use client";

import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import {
  Activity,
  Archive,
  ArrowLeft,
  Check,
  Columns2,
  Copy,
  ExternalLink,
  FileDiff,
  GitCompare,
  Home,
  Lock,
  Play,
  Trash2,
} from "lucide-react";
import { CodeDiffViewer } from "../../../components/CodeDiffViewer";
import { ErrorBoundary } from "../../../components/ErrorBoundary";
import { ResizableSplit } from "../../../components/ResizableSplit";
import { RuntimeDiffPanel } from "../../../components/RuntimeDiffPanel";
import {
  RelaunchSnapshotResponse,
  SnapshotRecord,
  readApiJson,
} from "../../../components/types";
import { apiFetch } from "../../../lib/auth-client";

type SnapshotViewTab = "both" | "diff" | "runtime";

export default function SnapshotArchivePage() {
  const params = useParams<{ snapshotId: string }>();
  const searchParams = useSearchParams();
  const snapshotId = params.snapshotId;
  const shareToken = searchParams.get("token");

  return (
    <ErrorBoundary>
      <Suspense
        fallback={
          <div className="flex min-h-screen items-center justify-center bg-[#F4F4F5] text-xs text-[#52525B]">
            Loading snapshot archive...
          </div>
        }
      >
        <SnapshotArchiveContent
          key={`${snapshotId}:${shareToken ?? ""}`}
          snapshotId={snapshotId}
          shareToken={shareToken}
        />
      </Suspense>
    </ErrorBoundary>
  );
}

function SnapshotArchiveContent({
  snapshotId,
  shareToken,
}: {
  snapshotId: string;
  shareToken: string | null;
}) {
  const router = useRouter();

  const [snapshot, setSnapshot] = useState<SnapshotRecord | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [viewTab, setViewTab] = useState<SnapshotViewTab>("both");
  const [relaunching, setRelaunching] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [relaunchError, setRelaunchError] = useState<string | null>(null);
  const [copiedLink, setCopiedLink] = useState(false);

  useEffect(() => {
    let active = true;
    const tokenQs = shareToken ? `?token=${encodeURIComponent(shareToken)}` : "";
    apiFetch(`/api/snapshots/${encodeURIComponent(snapshotId)}${tokenQs}`)
      .then((res) => readApiJson<SnapshotRecord>(res, `Snapshot '${snapshotId}' unavailable.`))
      .then((rec) => {
        if (!active) return;
        setSnapshot(rec);
        if (!rec.diff_summary && rec.deltas.length > 0) {
          setViewTab("runtime");
        } else if (rec.diff_summary && rec.deltas.length === 0) {
          setViewTab("diff");
        }
      })
      .catch((err) => {
        if (active) {
          setError(err instanceof Error ? err.message : "Failed to load snapshot archive.");
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [snapshotId, shareToken]);

  const handleRelaunch = async () => {
    if (!snapshot) return;
    setRelaunchError(null);
    setRelaunching(true);
    try {
      const tokenQs = shareToken ? `?token=${encodeURIComponent(shareToken)}` : "";
      const res = await apiFetch(
        `/api/snapshots/${encodeURIComponent(snapshot.snapshot_id)}/relaunch${tokenQs}`,
        { method: "POST" }
      );
      const parsed = await readApiJson<RelaunchSnapshotResponse>(
        res,
        "Sign in on Home to re-launch live sandboxes."
      );
      router.push(`/session/${parsed.session_id}`);
    } catch (err) {
      setRelaunchError(err instanceof Error ? err.message : "Failed to re-launch live sandboxes.");
      setRelaunching(false);
    }
  };

  const handleDeleteSnapshot = async () => {
    if (!snapshot) return;
    setDeleting(true);
    setRelaunchError(null);
    try {
      const res = await apiFetch(`/api/snapshots/${encodeURIComponent(snapshot.snapshot_id)}`, {
        method: "DELETE",
      });
      await readApiJson(res, "Failed to delete snapshot.");
      router.push("/");
    } catch (err) {
      setRelaunchError(err instanceof Error ? err.message : "Failed to delete snapshot.");
      setDeleting(false);
    }
  };

  const handleCopyShareLink = () => {
    if (typeof window === "undefined") return;
    try {
      void navigator.clipboard.writeText(window.location.href);
      setCopiedLink(true);
      setTimeout(() => setCopiedLink(false), 2500);
    } catch {}
  };

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#F4F4F5] text-xs text-[#52525B]">
        Loading snapshot {snapshotId}...
      </div>
    );
  }

  if (error || !snapshot) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center bg-[#F4F4F5] p-6">
        <div className="w-full max-w-md rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6 text-center">
          <Lock className="mx-auto mb-2 h-5 w-5 text-[#0891B2]" />
          <h1 className="text-sm font-semibold text-[#18181B]">Snapshot Unavailable</h1>
          <p className="mt-2 text-xs text-[#B91C1C]">
            {error || "This snapshot archive could not be accessed or has expired."}
          </p>
          <Link
            href="/"
            className="mt-4 inline-flex items-center gap-1.5 rounded bg-[#0891B2] px-4 py-2 text-xs font-medium text-[#FFFFFF]"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Sign in / Return Home
          </Link>
        </div>
      </div>
    );
  }

  const hasDiff = Boolean(snapshot.diff_summary);
  const serviceNames = snapshot.services.map((s) => s.name);
  const isOwnerView = snapshot.owner_id && snapshot.owner_id !== "redacted";

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-[#FFFFFF] text-[#18181B]">
      <header className="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-4 py-1.5">
        <div className="flex min-w-0 items-center gap-2.5">
          <Link href="/" className="flex items-center gap-1.5 text-sm font-semibold tracking-tight text-[#18181B] hover:text-[#0891B2]">
            <svg width="18" height="18" viewBox="0 0 20 20" fill="none" aria-hidden="true">
              <line x1="6" y1="5.5" x2="6" y2="14.5" stroke="#18181B" strokeWidth="1.6" strokeLinecap="round" />
              <path d="M6 12C6 9.5 14 10 14 7.5" stroke="#0891B2" strokeWidth="1.6" strokeLinecap="round" />
              <circle cx="6" cy="4.5" r="2.2" fill="#FFFFFF" stroke="#18181B" strokeWidth="1.6" />
              <circle cx="6" cy="15.5" r="2.2" fill="#FFFFFF" stroke="#18181B" strokeWidth="1.6" />
              <circle cx="14" cy="6.5" r="2.4" fill="#0891B2" />
            </svg>
            <span className="hidden md:inline">branchbox</span>
          </Link>

          <Link
            href="/"
            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 text-[11px] font-medium text-[#18181B] hover:border-[#0891B2] hover:bg-[#FFFFFF] hover:text-[#0891B2]"
          >
            <Home className="h-3 w-3 text-[#0891B2]" />
            <span>Home</span>
          </Link>

          <span className="text-[#E4E4E7]">/</span>

          {snapshot.repo_url.startsWith("https://") ? (
            <a
              href={snapshot.repo_url}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 truncate font-mono text-xs font-semibold text-[#18181B] hover:text-[#0891B2]"
            >
              <span>{snapshot.owner}/{snapshot.repo_name}</span>
              <ExternalLink className="h-3 w-3 text-[#71717A]" />
            </a>
          ) : (
            <span className="truncate font-mono text-xs font-semibold text-[#18181B]">
              {snapshot.owner}/{snapshot.repo_name}
            </span>
          )}

          <div className="hidden items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 font-mono text-[11px] lg:inline-flex">
            <span className="text-[#18181B]">
              {snapshot.base_branch}
              {snapshot.base_sha ? ` (${snapshot.base_sha.slice(0, 7)})` : ""}
            </span>
            {snapshot.compare_branch && (
              <>
                <GitCompare className="h-3 w-3 text-[#0891B2]" />
                <span className="text-[#0891B2]">
                  {snapshot.compare_branch}
                  {snapshot.compare_sha ? ` (${snapshot.compare_sha.slice(0, 7)})` : ""}
                </span>
              </>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {hasDiff && (
            <div className="inline-flex items-center rounded-md border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
              <button
                type="button"
                onClick={() => setViewTab("both")}
                className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-medium ${
                  viewTab === "both" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B]"
                }`}
              >
                <Columns2 className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Split Archive</span>
              </button>
              <button
                type="button"
                onClick={() => setViewTab("diff")}
                className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-medium ${
                  viewTab === "diff" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B]"
                }`}
              >
                <FileDiff className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Code Diff</span>
              </button>
              <button
                type="button"
                onClick={() => setViewTab("runtime")}
                className={`inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-medium ${
                  viewTab === "runtime" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B]"
                }`}
              >
                <Activity className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Runtime Deltas</span>
                <span className="rounded bg-[#E4E4E7] px-1 font-mono text-[10px] text-[#18181B]">
                  {snapshot.deltas.length}
                </span>
              </button>
            </div>
          )}

          <button
            type="button"
            onClick={handleCopyShareLink}
            className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-xs font-medium text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
          >
            {copiedLink ? <Check className="h-3.5 w-3.5 text-[#0891B2]" /> : <Copy className="h-3.5 w-3.5 text-[#52525B]" />}
            <span className="hidden sm:inline">{copiedLink ? "Copied" : "Copy Link"}</span>
          </button>

          {isOwnerView && (
            <button
              type="button"
              disabled={deleting}
              onClick={() => void handleDeleteSnapshot()}
              className="inline-flex h-8 items-center gap-1.5 rounded border border-[#DC2626]/40 bg-[#FEF2F2] px-2.5 text-xs font-medium text-[#B91C1C] hover:bg-[#FEE2E2] disabled:opacity-50"
            >
              <Trash2 className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">{deleting ? "Deleting..." : "Delete"}</span>
            </button>
          )}
        </div>
      </header>

      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-[#E4E4E7] bg-[#F4F4F5] px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="inline-flex items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[11px] font-semibold text-[#18181B]">
            <Archive className="h-3.5 w-3.5 text-[#0891B2]" />
            Snapshot Archive
          </span>
          <span className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[10.5px] text-[#52525B]">
            {snapshot.is_public ? "Public Token Share (Redacted)" : "Private Owner Archive"}
          </span>
          <span className="text-[11px] text-[#52525B]">
            Saved {new Date(snapshot.created_at).toLocaleString()}
            {snapshot.expires_at ? ` · Expires ${new Date(snapshot.expires_at).toLocaleDateString()}` : ""}
          </span>
        </div>

        <button
          type="button"
          disabled={relaunching}
          onClick={() => void handleRelaunch()}
          className="inline-flex h-8 items-center gap-1.5 rounded bg-[#0891B2] px-3.5 text-xs font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
        >
          <Play className="h-3.5 w-3.5" />
          <span>{relaunching ? "Re-Launching Sandboxes..." : "Re-Launch Live Sandboxes"}</span>
        </button>
      </div>

      {relaunchError && (
        <div
          role="alert"
          className="flex items-center justify-between border-b border-[#DC2626]/30 bg-[#FEF2F2] px-4 py-2 text-xs text-[#B91C1C]"
        >
          <span>{relaunchError}</span>
          <button type="button" onClick={() => setRelaunchError(null)} className="font-mono text-[11px] underline">
            dismiss
          </button>
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col">
        {hasDiff && snapshot.diff_summary ? (
          viewTab === "diff" ? (
            <CodeDiffViewer
              sessionId={snapshot.session_id}
              snapshotId={snapshot.snapshot_id}
              snapshotToken={shareToken}
              baseBranch={snapshot.base_sha || snapshot.base_branch}
              compareBranch={snapshot.compare_sha || snapshot.compare_branch || snapshot.base_branch}
              diffSummary={snapshot.diff_summary}
              diffLoading={false}
              diffError={null}
              onRefreshDiff={() => {}}
            />
          ) : viewTab === "runtime" ? (
            <RuntimeDiffPanel
              sessionId={snapshot.session_id}
              baseBranch={snapshot.base_branch}
              compareBranch={snapshot.compare_branch || snapshot.base_branch}
              hasSecondaryApi={false}
              canReplay={false}
              deltas={snapshot.deltas}
              logs={[]}
              serviceNames={serviceNames}
              onAddDelta={() => {}}
              onClearDeltas={() => {}}
              readOnly
            />
          ) : (
            <ResizableSplit
              direction="horizontal"
              initialPercent={50}
              minPercent={25}
              maxPercent={75}
              first={
                <CodeDiffViewer
                  sessionId={snapshot.session_id}
                  snapshotId={snapshot.snapshot_id}
                  snapshotToken={shareToken}
                  baseBranch={snapshot.base_sha || snapshot.base_branch}
                  compareBranch={snapshot.compare_sha || snapshot.compare_branch || snapshot.base_branch}
                  diffSummary={snapshot.diff_summary}
                  diffLoading={false}
                  diffError={null}
                  onRefreshDiff={() => {}}
                />
              }
              second={
                <RuntimeDiffPanel
                  sessionId={snapshot.session_id}
                  baseBranch={snapshot.base_branch}
                  compareBranch={snapshot.compare_branch || snapshot.base_branch}
                  hasSecondaryApi={false}
                  canReplay={false}
                  deltas={snapshot.deltas}
                  logs={[]}
                  serviceNames={serviceNames}
                  onAddDelta={() => {}}
                  onClearDeltas={() => {}}
                  readOnly
                />
              }
            />
          )
        ) : snapshot.deltas.length > 0 ? (
          <RuntimeDiffPanel
            sessionId={snapshot.session_id}
            baseBranch={snapshot.base_branch}
            compareBranch={snapshot.compare_branch || snapshot.base_branch}
            hasSecondaryApi={false}
            canReplay={false}
            deltas={snapshot.deltas}
            logs={[]}
            serviceNames={serviceNames}
            onAddDelta={() => {}}
            onClearDeltas={() => {}}
            readOnly
          />
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center bg-[#F4F4F5] p-6 text-center">
            <div className="max-w-md rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6">
              <h2 className="text-sm font-semibold text-[#18181B]">Single-Branch Sandbox Snapshot</h2>
              <p className="mt-2 text-xs text-[#52525B]">
                This snapshot preserves{" "}
                <code className="font-mono text-[#18181B]">
                  {snapshot.owner}/{snapshot.repo_name}@{snapshot.base_branch}
                </code>{" "}
                ({snapshot.services.length} recorded service{snapshot.services.length === 1 ? "" : "s"}).
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
