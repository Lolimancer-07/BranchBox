"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import dynamic from "next/dynamic";
import { useParams, useRouter } from "next/navigation";
import {
  Activity,
  AlertTriangle,
  ArrowLeft,
  Check,
  Columns2,
  Copy,
  ExternalLink,
  FileDiff,
  FolderPlus,
  GitCompare,
  Home,
  LayoutGrid,
  LogOut,
  Play,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  Square,
  Terminal,
  X,
} from "lucide-react";
import { AuthGate } from "../../../components/AuthGate";
import { ErrorBoundary } from "../../../components/ErrorBoundary";
import { MultiBranchLogDrawer } from "../../../components/MultiBranchLogDrawer";
import {
  OverridesDraft,
  OverridesEditor,
  createEmptyOverridesDraft,
  serializeOverridesDraft,
} from "../../../components/OverridesEditor";
import { RepoForm } from "../../../components/RepoForm";
import { ResizableSplit } from "../../../components/ResizableSplit";
import { RuntimeDiffPanel } from "../../../components/RuntimeDiffPanel";
import { SecurityGovernanceBar } from "../../../components/SecurityGovernanceBar";
import { ShareSnapshotButton } from "../../../components/ShareSnapshotButton";
import { SplitPreviewWorkspace } from "../../../components/SplitPreviewWorkspace";
import { BranchInstance, statusBadgeStyle } from "../../../components/types";
import { useSessionWorkspace } from "../../../hooks/useSessionWorkspace";
import { apiFetch } from "../../../lib/auth-client";
import { mark } from "../../../lib/perf";

const CodeDiffViewer = dynamic(
  () => import("../../../components/CodeDiffViewer").then((mod) => mod.CodeDiffViewer),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-full items-center justify-center p-6 text-xs text-[#52525B]">
        Loading diff viewer…
      </div>
    ),
  }
);

const TerminalPane = dynamic(
  () => import("../../../components/TerminalPane").then((mod) => mod.TerminalPane),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-full items-center justify-center p-6 text-xs text-[#52525B]">
        Loading terminal…
      </div>
    ),
  }
);

export default function SessionWorkspacePage() {
  return (
    <ErrorBoundary>
      <AuthGate>
        {() => <SessionWorkspaceView />}
      </AuthGate>
    </ErrorBoundary>
  );
}

function SessionWorkspaceView() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const sessionId = params.id;

  const {
    session,
    sessionError,
    actionError,
    setActionError,
    pollWarning,
    viewMode,
    setViewMode,
    diffSummary,
    diffLoading,
    diffError,
    deltas,
    setDeltas,
    unreadDivergences,
    logs,
    setLogs,
    wsState,
    isStopping,
    isExiting,
    isRelaunching,
    relaunchError,
    isRetrying,
    retryError,
    setRetryError,
    isRefreshing,
    drawerTab,
    setDrawerTab,
    terminalBranch,
    setTerminalBranch,
    compareOpen,
    setCompareOpen,
    repoBranches,
    branchesLoading,
    branchesError,
    selectedCompareBranch,
    setSelectedCompareBranch,
    compareActionLoading,
    compareActionError,
    branchNames,
    activeTerminalInstance,
    latestLogsByBranch,
    serviceNames,
    isMultiBranch,
    activeCompareRef,
    showCompareTabs,
    hasSecondaryApi,
    canReplay,
    availableCompareBranches,
    fetchSession,
    fetchDiff,
    appendDelta,
    handleOpenTerminal,
    handleToggleTerminalView,
    handleToggleCompare,
    handleInspectCodeDiff,
    handleLaunchSideBySide,
    handleRestartBranch,
    handleStopSession,
    handleExitRepo,
    handleRelaunchRepo,
    handleRetrySession,
    handleManualRefresh,
    handleExtendSession,
  } = useSessionWorkspace(sessionId);

  useEffect(() => {
    mark("workspace-mount");
  }, []);

  const [newRepoOpen, setNewRepoOpen] = useState(false);
  const [stopCurrentOnNewRepo, setStopCurrentOnNewRepo] = useState(false);
  const [copiedRepo, setCopiedRepo] = useState(false);
  const [retryModalOpen, setRetryModalOpen] = useState(false);
  const [retryDraft, setRetryDraft] = useState<OverridesDraft>(() => createEmptyOverridesDraft());
  const [retryValidationError, setRetryValidationError] = useState<string | null>(null);

  useEffect(() => {
    if (!newRepoOpen && !retryModalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setNewRepoOpen(false);
        setRetryModalOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [newRepoOpen, retryModalOpen]);

  const openRetryWithOverrides = (instance?: BranchInstance) => {
    setRetryError(null);
    setRetryValidationError(null);
    setRetryDraft(
      createEmptyOverridesDraft({
        root_subdir:
          session?.override_root_subdir ??
          (instance?.detected_stack?.root_subdir && instance.detected_stack.root_subdir !== "."
            ? instance.detected_stack.root_subdir
            : undefined),
        port: instance?.detected_upstream_port ?? instance?.detected_stack?.primary_web_port ?? undefined,
      })
    );
    setRetryModalOpen(true);
  };

  const handleSubmitRetryOverrides = async () => {
    const serialized = serializeOverridesDraft(retryDraft);
    if (serialized.error) {
      setRetryValidationError(serialized.error);
      return;
    }
    setRetryValidationError(null);
    const ok = await handleRetrySession(serialized.overrides);
    if (ok) {
      setRetryModalOpen(false);
    }
  };

  const handleCopyRepoUrl = () => {
    if (!session?.repo_url) return;
    try {
      void navigator.clipboard.writeText(session.repo_url);
      setCopiedRepo(true);
      setTimeout(() => setCopiedRepo(false), 1500);
    } catch {
      // Ignore clipboard permission errors
    }
  };

  if (sessionError && !session) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center bg-[#F4F4F5] p-6">
        <div className="w-full max-w-md rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6 text-center">
          <h1 className="text-sm font-semibold text-[#18181B]">Session Unavailable</h1>
          <p className="mt-2 text-xs text-[#B91C1C]">{sessionError}</p>
          <button
            type="button"
            onClick={() => router.push("/")}
            className="mt-4 inline-flex items-center gap-1.5 rounded bg-[#0891B2] px-4 py-2 text-xs font-medium text-[#FFFFFF]"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to BranchBox
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-[#FFFFFF] text-[#18181B]">
      <header className="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1.5 sm:px-4">
        <div className="flex min-w-0 items-center gap-2">
          <Link
            href="/"
            title="Return to BranchBox Home"
            className="flex items-center gap-1.5 text-sm font-semibold tracking-tight text-[#18181B] hover:text-[#0891B2]"
          >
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
            title="Home dashboard (keeps current sandbox running)"
            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:bg-[#FFFFFF] hover:text-[#0891B2]"
          >
            <Home className="h-3 w-3 text-[#0891B2]" />
            <span>Home</span>
          </Link>

          {session && (
            <>
              <span className="text-[#E4E4E7]">/</span>
              <div className="flex min-w-0 items-center gap-1">
                {session.repo_url.startsWith("https://") ? (
                  <a
                    href={session.repo_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    title={`Open ${session.repo_url} on GitHub`}
                    className="hidden items-center gap-1 truncate font-mono text-xs font-medium text-[#18181B] hover:text-[#0891B2] sm:inline-flex"
                  >
                    <span className="truncate">{session.owner}/{session.repo_name}</span>
                    <ExternalLink className="h-3 w-3 shrink-0 text-[#71717A]" />
                  </a>
                ) : (
                  <span className="hidden truncate font-mono text-xs font-medium text-[#18181B] sm:inline">
                    {session.owner}/{session.repo_name}
                  </span>
                )}
                <button
                  type="button"
                  onClick={handleCopyRepoUrl}
                  title="Copy repository URL"
                  className="hidden rounded p-1 text-[#71717A] transition-colors hover:bg-[#F4F4F5] hover:text-[#18181B] sm:inline-flex"
                >
                  {copiedRepo ? <Check className="h-3 w-3 text-[#10B981]" /> : <Copy className="h-3 w-3" />}
                </button>
              </div>
              <div className="hidden items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 font-mono text-[11px] xl:inline-flex">
                <span className="text-[#18181B]">{session.base_branch}</span>
                {activeCompareRef && (
                  <>
                    <GitCompare className="h-3 w-3 text-[#0891B2]" />
                    <span className="text-[#0891B2]">{activeCompareRef}</span>
                  </>
                )}
                {session.instances.length > 2 && (
                  <span className="text-[#52525B]">+{session.instances.length - 2}</span>
                )}
              </div>
              <span className={`rounded border px-2 py-0.5 font-mono text-[10px] font-medium uppercase ${statusBadgeStyle(session.status)}`}>
                {session.status}
              </span>
            </>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {showCompareTabs && (
            <div className="inline-flex items-center rounded-md border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
              <button
                type="button"
                onClick={() => setViewMode("split")}
                className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                  viewMode === "split" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <Columns2 className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">{isMultiBranch ? "Live Split" : "Preview"}</span>
              </button>
              <button
                type="button"
                onClick={() => setViewMode("diff")}
                className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                  viewMode === "diff" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <FileDiff className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Code Diff</span>
              </button>
              {isMultiBranch ? (
                <>
                  <button
                    type="button"
                    onClick={() => setViewMode("runtime")}
                    className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                      viewMode === "runtime" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B] hover:text-[#18181B]"
                    }`}
                  >
                    <Activity className="h-3.5 w-3.5" />
                    <span className="hidden sm:inline">Runtime Diff</span>
                    {unreadDivergences > 0 && (
                      <span className="rounded-full bg-[#0891B2] px-1.5 py-0.5 font-mono text-[9.5px] font-semibold text-[#FFFFFF]">
                        {unreadDivergences}
                      </span>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => setViewMode("split_runtime")}
                    className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                      viewMode === "split_runtime" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B] hover:text-[#18181B]"
                    }`}
                  >
                    <LayoutGrid className="h-3.5 w-3.5" />
                    <span className="hidden sm:inline">Split + Runtime</span>
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  onClick={() => setViewMode("both")}
                  className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                    viewMode === "both" ? "bg-[#FFFFFF] text-[#0891B2]" : "text-[#52525B] hover:text-[#18181B]"
                  }`}
                >
                  <LayoutGrid className="h-3.5 w-3.5" />
                  <span className="hidden sm:inline">Preview + Diff</span>
                </button>
              )}
            </div>
          )}

          {session && session.status !== "stopped" && (
            <button
              type="button"
              onClick={handleToggleTerminalView}
              className={`inline-flex h-8 items-center gap-1.5 rounded border px-2.5 text-xs font-medium transition-colors ${
                viewMode === "terminal"
                  ? "border-[#0891B2] bg-[#0891B2]/10 text-[#0891B2]"
                  : "border-[#E4E4E7] bg-[#FFFFFF] text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
              }`}
            >
              <Terminal className="h-3.5 w-3.5" />
              <span className="hidden md:inline">Terminal</span>
            </button>
          )}

          {session && !isMultiBranch && session.status !== "stopped" && (
            <button
              type="button"
              onClick={handleToggleCompare}
              className={`inline-flex h-8 items-center gap-1.5 rounded border px-2.5 text-xs font-medium transition-colors ${
                compareOpen
                  ? "border-[#0891B2] bg-[#0891B2]/10 text-[#0891B2]"
                  : "border-[#E4E4E7] bg-[#FFFFFF] text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
              }`}
            >
              <GitCompare className="h-3.5 w-3.5 text-[#0891B2]" />
              <span className="hidden sm:inline">{activeCompareRef ? "Change Compare" : "Compare"}</span>
            </button>
          )}

          {session && !isMultiBranch && activeCompareRef && session.status !== "stopped" && (
            <button
              type="button"
              disabled={compareActionLoading}
              onClick={() => void handleLaunchSideBySide(activeCompareRef)}
              className="hidden h-8 items-center gap-1.5 rounded border border-[#0891B2]/40 bg-[#0891B2]/10 px-2.5 text-xs font-medium text-[#0891B2] transition-colors hover:bg-[#0891B2] hover:text-[#FFFFFF] disabled:opacity-50 lg:inline-flex"
            >
              <Play className="h-3 w-3" />
              <span>{compareActionLoading ? "Launching..." : `Run ${activeCompareRef} Live`}</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => void handleManualRefresh()}
            disabled={isRefreshing}
            title="Refresh session status"
            className="inline-flex h-8 items-center justify-center rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-xs font-medium text-[#52525B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin text-[#0891B2]" : ""}`} />
          </button>

          <ShareSnapshotButton sessionId={sessionId} disabled={!session} />

          <button
            type="button"
            onClick={() => setNewRepoOpen(true)}
            className="inline-flex h-8 items-center gap-1.5 rounded border border-[#0891B2]/40 bg-[#0891B2]/10 px-2.5 text-xs font-medium text-[#0891B2] transition-colors hover:bg-[#0891B2] hover:text-[#FFFFFF]"
          >
            <FolderPlus className="h-3.5 w-3.5" />
            <span>New Repo</span>
          </button>

          {session && session.status !== "stopped" && (
            <button
              type="button"
              onClick={() => void handleStopSession()}
              disabled={isStopping || isExiting}
              className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-xs font-medium text-[#B91C1C] transition-colors hover:border-[#DC2626] hover:bg-[#FEF2F2] disabled:opacity-50"
            >
              <Square className="h-3 w-3" />
              <span className="hidden sm:inline">{isStopping ? "Stopping..." : "Stop"}</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => void handleExitRepo()}
            disabled={isExiting || isStopping}
            className="inline-flex h-8 items-center gap-1.5 rounded border border-[#DC2626]/40 bg-[#FEF2F2] px-2.5 text-xs font-medium text-[#B91C1C] transition-colors hover:border-[#DC2626] hover:bg-[#FEE2E2] disabled:opacity-50"
          >
            <LogOut className="h-3.5 w-3.5" />
            <span>{isExiting ? "Exiting..." : "Exit Repo"}</span>
          </button>
        </div>
      </header>

      {session && (
        <SecurityGovernanceBar
          sessionStatus={session.status}
          expiresAt={session.expires_at}
          maxExpiresAt={session.max_expires_at}
          extendedCount={session.extended_count}
          posture={session.instances.find((i) => i.security_posture)?.security_posture ?? null}
          onExtendSession={handleExtendSession}
        />
      )}

      {actionError && (
        <div
          role="alert"
          className="flex items-center justify-between border-b border-[#DC2626]/30 bg-[#FEF2F2] px-4 py-1.5 text-xs text-[#B91C1C]"
        >
          <span>{actionError}</span>
          <button type="button" onClick={() => setActionError(null)} className="font-mono text-[11px] underline">
            dismiss
          </button>
        </div>
      )}

      {session && (session.status === "stopped" || session.status === "failed") && (
        <div
          className={`flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2 text-xs ${
            session.status === "failed"
              ? "border-[#DC2626]/30 bg-[#FEF2F2] text-[#B91C1C]"
              : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]"
          }`}
        >
          <span className="font-medium">
            {relaunchError
              ? relaunchError
              : session.status === "stopped"
              ? "This repository sandbox is stopped and all containers are cleaned up."
              : "This repository sandbox failed to start. Check the logs below or relaunch."}
          </span>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => openRetryWithOverrides(session.instances.find((i) => i.status === "failed"))}
              className="inline-flex h-7 items-center gap-1.5 rounded border border-[#0891B2]/50 bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#0891B2] hover:bg-[#0891B2]/10"
            >
              <SlidersHorizontal className="h-3 w-3" />
              <span>Retry with Overrides</span>
            </button>
            <button
              type="button"
              onClick={() => void handleRelaunchRepo()}
              disabled={isRelaunching}
              className="inline-flex h-7 items-center gap-1.5 rounded bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
            >
              <RotateCcw className={`h-3 w-3 ${isRelaunching ? "animate-spin" : ""}`} />
              <span>{isRelaunching ? "Relaunching..." : "Relaunch Repo"}</span>
            </button>
            <Link
              href="/"
              className="inline-flex h-7 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#18181B]"
            >
              <Home className="h-3 w-3" />
              <span>Home</span>
            </Link>
          </div>
        </div>
      )}

      {session && pollWarning && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#F59E0B]/40 bg-[#FEF3C7] px-3 py-1.5 text-[11px] text-[#92400E]">
          <span className="inline-flex items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-[#D97706]" />
            <span>{pollWarning}</span>
          </span>
          <button
            type="button"
            onClick={() => void fetchSession()}
            className="inline-flex items-center gap-1 rounded border border-[#D97706]/40 bg-[#FFFFFF] px-2 py-0.5 font-medium text-[#92400E]"
          >
            <RefreshCw className="h-3 w-3" />
            Retry
          </button>
        </div>
      )}

      {compareOpen && session && !isMultiBranch && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[#E4E4E7] bg-[#F4F4F5] px-4 py-2.5 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-[#18181B]">
              <GitCompare className="h-3.5 w-3.5 text-[#0891B2]" />
              Compare <code className="rounded bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[11px]">{session.base_branch}</code> with:
            </span>

            {branchesLoading ? (
              <span className="font-mono text-[11px] text-[#52525B]">Loading branches...</span>
            ) : availableCompareBranches.length > 0 ? (
              <select
                value={selectedCompareBranch}
                onChange={(e) => setSelectedCompareBranch(e.target.value)}
                aria-label="Branch to compare"
                className="h-8 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-xs text-[#18181B]"
              >
                {availableCompareBranches.map((b) => (
                  <option key={b.name} value={b.name}>
                    {b.name} ({b.commit_sha.slice(0, 7)})
                  </option>
                ))}
              </select>
            ) : session.repo_url.startsWith("https://") && repoBranches.length === 1 ? (
              <span className="font-mono text-[11px] text-[#52525B]">
                Only 1 branch ({session.base_branch}) exists in this repository.
              </span>
            ) : (
              <input
                type="text"
                value={selectedCompareBranch}
                onChange={(e) => setSelectedCompareBranch(e.target.value)}
                placeholder="Enter branch name..."
                className="h-8 w-48 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-xs"
              />
            )}

            <button
              type="button"
              disabled={!selectedCompareBranch.trim() || compareActionLoading}
              onClick={() => void handleInspectCodeDiff()}
              className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 text-xs font-medium text-[#18181B] disabled:opacity-50"
            >
              <FileDiff className="h-3.5 w-3.5 text-[#0891B2]" />
              View Code Diff
            </button>

            <button
              type="button"
              disabled={!selectedCompareBranch.trim() || compareActionLoading}
              onClick={() => void handleLaunchSideBySide()}
              className="inline-flex h-8 items-center gap-1.5 rounded bg-[#0891B2] px-3 text-xs font-medium text-[#FFFFFF] disabled:opacity-50"
            >
              <Columns2 className="h-3.5 w-3.5" />
              {compareActionLoading ? "Launching..." : "Run Live Side-by-Side"}
            </button>
          </div>

          <div className="flex items-center gap-2">
            {(branchesError || compareActionError) && (
              <span className="text-[11px] text-[#B91C1C]">{compareActionError || branchesError}</span>
            )}
            <button type="button" onClick={() => setCompareOpen(false)} className="rounded p-1 text-[#52525B]">
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col">
        {!session ? (
          <div className="flex flex-1 items-center justify-center bg-[#F4F4F5] text-xs text-[#52525B]">
            Loading session {sessionId}...
          </div>
        ) : viewMode === "split" ? (
          <SplitPreviewWorkspace
            instances={session.instances}
            latestLogsByBranch={latestLogsByBranch}
            onRestartBranch={handleRestartBranch}
            onOpenTerminal={handleOpenTerminal}
            onRetryWithOverrides={openRetryWithOverrides}
          />
        ) : viewMode === "terminal" ? (
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[#FFFFFF]">
            {session.instances.length > 1 && (
              <div className="flex flex-wrap items-center gap-1.5 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1.5">
                <span className="font-mono text-[10px] uppercase text-[#52525B]">Sandbox Branch:</span>
                {session.instances.map((inst) => (
                  <button
                    key={inst.instance_id}
                    type="button"
                    onClick={() => setTerminalBranch(inst.branch_name)}
                    className={`rounded border px-2 py-0.5 font-mono text-[10.5px] transition-colors ${
                      (terminalBranch || activeTerminalInstance?.branch_name) === inst.branch_name
                        ? "border-[#0891B2] bg-[#0891B2]/10 text-[#0891B2]"
                        : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B] hover:text-[#18181B]"
                    }`}
                  >
                    {inst.branch_name}
                  </button>
                ))}
              </div>
            )}
            <TerminalPane
              sessionId={sessionId}
              instanceId={activeTerminalInstance?.instance_id}
              branchName={activeTerminalInstance?.branch_name ?? session.base_branch}
              containerId={activeTerminalInstance?.container_id}
              terminalAvailable={activeTerminalInstance?.terminal_available}
              status={activeTerminalInstance?.status ?? session.status}
              className="flex-1"
            />
          </div>
        ) : viewMode === "diff" ? (
          <CodeDiffViewer
            sessionId={sessionId}
            baseBranch={session.base_branch}
            compareBranch={activeCompareRef || session.base_branch}
            diffSummary={diffSummary}
            diffLoading={diffLoading}
            diffError={diffError}
            onRefreshDiff={() => void fetchDiff(activeCompareRef || undefined)}
          />
        ) : viewMode === "runtime" && isMultiBranch ? (
          <RuntimeDiffPanel
            sessionId={sessionId}
            baseBranch={session.base_branch}
            compareBranch={session.compare_branch || session.instances[1]?.branch_name || session.base_branch}
            hasSecondaryApi={hasSecondaryApi}
            canReplay={canReplay}
            deltas={deltas}
            logs={logs}
            serviceNames={serviceNames}
            onAddDelta={(d) => appendDelta(d, false)}
            onClearDeltas={() => setDeltas([])}
          />
        ) : viewMode === "split_runtime" && isMultiBranch ? (
          <ResizableSplit
            direction="vertical"
            initialPercent={54}
            minPercent={24}
            maxPercent={78}
            first={
              <SplitPreviewWorkspace
                instances={session.instances}
                latestLogsByBranch={latestLogsByBranch}
                onRestartBranch={handleRestartBranch}
                onOpenTerminal={handleOpenTerminal}
                onRetryWithOverrides={openRetryWithOverrides}
              />
            }
            second={
              <RuntimeDiffPanel
                sessionId={sessionId}
                baseBranch={session.base_branch}
                compareBranch={session.compare_branch || session.instances[1]?.branch_name || session.base_branch}
                hasSecondaryApi={hasSecondaryApi}
                canReplay={canReplay}
                deltas={deltas}
                logs={logs}
                serviceNames={serviceNames}
                onAddDelta={(d) => appendDelta(d, false)}
                onClearDeltas={() => setDeltas([])}
              />
            }
          />
        ) : (
          <ResizableSplit
            direction="horizontal"
            initialPercent={50}
            minPercent={22}
            maxPercent={78}
            first={
              <SplitPreviewWorkspace
                instances={session.instances}
                latestLogsByBranch={latestLogsByBranch}
                onRestartBranch={handleRestartBranch}
                onOpenTerminal={handleOpenTerminal}
                onRetryWithOverrides={openRetryWithOverrides}
              />
            }
            second={
              <CodeDiffViewer
                sessionId={sessionId}
                baseBranch={session.base_branch}
                compareBranch={activeCompareRef || session.base_branch}
                diffSummary={diffSummary}
                diffLoading={diffLoading}
                diffError={diffError}
                onRefreshDiff={() => void fetchDiff(activeCompareRef || undefined)}
              />
            }
          />
        )}

        {viewMode !== "terminal" && (
          <MultiBranchLogDrawer
            sessionId={sessionId}
            instances={session?.instances ?? []}
            branches={branchNames}
            serviceNames={serviceNames}
            logs={logs}
            wsState={wsState}
            activeTab={drawerTab}
            onTabChange={setDrawerTab}
            selectedTerminalBranch={terminalBranch}
            onSelectTerminalBranch={setTerminalBranch}
            onClear={() => setLogs([])}
          />
        )}
      </div>

      {retryModalOpen && session && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Retry Session with Overrides"
          onClick={(e) => {
            if (e.target === e.currentTarget) setRetryModalOpen(false);
          }}
          className="fixed inset-0 z-50 flex items-center justify-center bg-[#18181B]/45 p-4 backdrop-blur-[1px]"
        >
          <div className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] shadow-xl">
            <div className="flex items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-5 py-3">
              <div className="flex items-center gap-2">
                <SlidersHorizontal className="h-4 w-4 text-[#0891B2]" />
                <h2 className="text-sm font-semibold text-[#18181B]">
                  Retry with Session Overrides
                </h2>
              </div>
              <button
                type="button"
                onClick={() => setRetryModalOpen(false)}
                aria-label="Close retry modal"
                className="rounded p-1 text-[#52525B] hover:bg-[#E4E4E7] hover:text-[#18181B]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="space-y-3 p-5">
              <p className="text-xs text-[#52525B]">
                Adjust root directory, start command, port, backing services, or resource profile
                and re-run <code className="font-mono text-[11px]">{session.owner}/{session.repo_name}</code>.
              </p>

              <OverridesEditor draft={retryDraft} onChange={setRetryDraft} compact />

              {(retryValidationError || retryError) && (
                <div
                  role="alert"
                  className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-2 text-xs text-[#B91C1C]"
                >
                  {retryValidationError || retryError}
                </div>
              )}

              <div className="flex items-center justify-end gap-2 border-t border-[#E4E4E7] pt-3">
                <button
                  type="button"
                  onClick={() => setRetryModalOpen(false)}
                  className="inline-flex h-8 items-center rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 text-xs font-medium text-[#18181B]"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  disabled={isRetrying}
                  onClick={() => void handleSubmitRetryOverrides()}
                  className="inline-flex h-8 items-center gap-1.5 rounded bg-[#0891B2] px-3.5 text-xs font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
                >
                  <RotateCcw className={`h-3.5 w-3.5 ${isRetrying ? "animate-spin" : ""}`} />
                  <span>{isRetrying ? "Retrying..." : "Retry Sandbox"}</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {newRepoOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Launch New Repository"
          onClick={(e) => {
            if (e.target === e.currentTarget) setNewRepoOpen(false);
          }}
          className="fixed inset-0 z-50 flex items-center justify-center bg-[#18181B]/45 p-4 backdrop-blur-[1px]"
        >
          <div className="w-full max-w-2xl rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] shadow-xl">
            <div className="flex items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-5 py-3">
              <div className="flex items-center gap-2">
                <FolderPlus className="h-4 w-4 text-[#0891B2]" />
                <h2 className="text-sm font-semibold text-[#18181B]">Launch New Repository</h2>
              </div>
              <button
                type="button"
                onClick={() => setNewRepoOpen(false)}
                aria-label="Close modal"
                className="rounded p-1 text-[#52525B] hover:bg-[#E4E4E7] hover:text-[#18181B]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="p-5">
              <RepoForm
                onSessionCreated={(newSess) => {
                  setNewRepoOpen(false);
                  router.push(`/session/${newSess.session_id}`);
                }}
                beforeLaunch={
                  stopCurrentOnNewRepo && session && session.status !== "stopped"
                    ? async () => {
                        await apiFetch(`/api/sessions/${sessionId}`, { method: "DELETE" });
                      }
                    : undefined
                }
              />

              {session && session.status !== "stopped" && (
                <label className="mt-4 flex cursor-pointer items-center gap-2 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-3 py-2 text-xs text-[#18181B]">
                  <input
                    type="checkbox"
                    checked={stopCurrentOnNewRepo}
                    onChange={(e) => setStopCurrentOnNewRepo(e.target.checked)}
                    className="h-3.5 w-3.5 rounded border-[#D4D4D8] text-[#0891B2]"
                  />
                  <span>
                    Stop current sandbox (<code className="font-mono text-[11px]">{session.owner}/{session.repo_name}</code>) when launching
                  </span>
                </label>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
