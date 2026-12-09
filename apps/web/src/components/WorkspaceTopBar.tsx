"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  Activity,
  Check,
  CircleStop,
  Clock,
  Columns2,
  Copy,
  ExternalLink,
  FileDiff,
  FolderPlus,
  GitCompare,
  LayoutGrid,
  LogOut,
  MoreHorizontal,
  Play,
  Bookmark,
  FolderGit2,
  KeyRound,
  Moon,
  RefreshCw,
  Rocket,
  RotateCcw,
  Rows2,
  SlidersHorizontal,
} from "lucide-react";
import { useDismissible } from "../hooks/useDismissible";
import { ViewMode } from "../hooks/useSessionWorkspace";
import { isGitHubAccountUser } from "../lib/projects-client";
import {
  ViewportMode,
  formatRemaining,
  isAtMaxTtlCap,
} from "../lib/workspace-format";
import AccountMenu from "./AccountMenu";
import { BrandLogo } from "./BrandLogo";
import { ShareSnapshotButton } from "./ShareSnapshotButton";
import { ViewportSwitcher } from "./ViewportSwitcher";
import {
  AuthConfigResponse,
  AuthUserResponse,
  ProjectResponse,
  SandboxSession,
  SessionAggregateStatus,
} from "./types";

interface WorkspaceTopBarProps {
  sessionId: string;
  session: SandboxSession | null;
  activeCompareRef: string | null;
  isMultiBranch: boolean;
  showCompareTabs: boolean;
  viewMode: ViewMode;
  onViewModeChange: (mode: ViewMode) => void;
  unreadDivergences: number;
  compareOpen: boolean;
  onToggleCompare: () => void;
  onLaunchSideBySide: (branch: string) => Promise<void>;
  compareActionLoading: boolean;
  onExtendSession: () => Promise<void>;
  onStopSession: () => Promise<void>;
  onExitRepo: () => Promise<void>;
  onOpenNewRepo: () => void;
  onManualRefresh: () => Promise<void>;
  onOpenRetryOverrides?: () => void;
  onRelaunchRepo?: () => Promise<void>;
  isRelaunching?: boolean;
  isStopping: boolean;
  isExiting: boolean;
  isRefreshing: boolean;
  viewport: ViewportMode;
  customWidthPx?: number;
  onViewportChange: (mode: ViewportMode) => void;
  splitOrientation?: "horizontal" | "vertical";
  onToggleSplitOrientation?: () => void;
  user?: AuthUserResponse | null;
  authConfig?: AuthConfigResponse | null;
  onLogout?: () => Promise<void> | void;
  project?: ProjectResponse | null;
  onOpenSecrets?: () => void;
  onOpenDeployments?: () => void;
  onSleepProject?: () => Promise<void> | void;
  isPuttingToSleep?: boolean;
  onSaveAsPersistentProject?: () => Promise<void> | void;
  isSavingPersistentProject?: boolean;
}

function getSessionStatusPillMeta(status: SessionAggregateStatus): {
  pillClass: string;
  dotClass: string;
  label: string;
  textClass: string;
} {
  switch (status) {
    case "running":
      return {
        pillClass: "bg-[#FFFFFF] border-[#E5E7EB]",
        dotClass: "bg-[#22C55E]",
        label: "Live",
        textClass: "text-[#15803D]",
      };
    case "failed":
      return {
        pillClass: "bg-[#FEF2F2] border-[#FECACA]",
        dotClass: "bg-[#DC2626]",
        label: "Failed",
        textClass: "text-[#DC2626]",
      };
    case "partial":
      return {
        pillClass: "bg-[#FFFBEB] border-[#FDE68A]",
        dotClass: "bg-[#F59E0B]",
        label: "Partial",
        textClass: "text-[#B45309]",
      };
    case "stopped":
      return {
        pillClass: "bg-[#F8FAFC] border-[#E5E7EB]",
        dotClass: "bg-[#CBD5E1]",
        label: "Stopped",
        textClass: "text-[#64748B]",
      };
    case "initializing":
    default:
      return {
        pillClass: "bg-[#ECFEFF] border-[#E5E7EB]",
        dotClass: "bg-[#0891B2] animate-pulse",
        label: "Building",
        textClass: "text-[#0E7490]",
      };
  }
}

export function WorkspaceTopBar({
  sessionId,
  session,
  activeCompareRef,
  isMultiBranch,
  showCompareTabs,
  viewMode,
  onViewModeChange,
  unreadDivergences,
  compareOpen,
  onToggleCompare,
  onLaunchSideBySide,
  compareActionLoading,
  onExtendSession,
  onStopSession,
  onExitRepo,
  onOpenNewRepo,
  onManualRefresh,
  onOpenRetryOverrides,
  onRelaunchRepo,
  isRelaunching = false,
  isStopping,
  isExiting,
  isRefreshing,
  viewport,
  customWidthPx,
  onViewportChange,
  splitOrientation = "horizontal",
  onToggleSplitOrientation,
  user,
  authConfig,
  onLogout,
  project,
  onOpenSecrets,
  onOpenDeployments,
  onSleepProject,
  isPuttingToSleep = false,
  onSaveAsPersistentProject,
  isSavingPersistentProject = false,
}: WorkspaceTopBarProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [isExtending, setIsExtending] = useState(false);
  const [copiedRepo, setCopiedRepo] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuContainerRef = useRef<HTMLDivElement | null>(null);

  useDismissible(menuOpen, () => setMenuOpen(false), menuContainerRef);

  const isStopped = session?.status === "stopped";
  const isUploadSession = Boolean(
    session && (session.source_type === "upload" || session.repo_url.startsWith("upload://"))
  );
  const displayRepoTitle = session
    ? isUploadSession
      ? session.project_name || session.repo_name
      : `${session.owner}/${session.repo_name}`
    : "";
  useEffect(() => {
    if (!session || isStopped) return;
    const id = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(id);
  }, [session, isStopped]);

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

  const handleExtend = async () => {
    setIsExtending(true);
    try {
      await onExtendSession();
    } finally {
      setIsExtending(false);
    }
  };

  const idleCountdown = formatRemaining(session?.expires_at, nowMs);
  const maxCountdown = formatRemaining(session?.max_expires_at, nowMs);
  const atMaxCap = isAtMaxTtlCap(session?.expires_at, session?.max_expires_at);

  const statusMeta = session
    ? getSessionStatusPillMeta(session.status)
    : getSessionStatusPillMeta("initializing");

  const compareDisplayBranch =
    session?.compare_branch ||
    session?.instances[1]?.branch_name ||
    activeCompareRef ||
    null;

  return (
    <header className="flex h-12 w-full shrink-0 items-center justify-between gap-4 border-b border-[#E5E7EB] bg-[#FFFFFF] px-4">
      {/* Left — Breadcrumb Navigation */}
      <nav aria-label="Workspace breadcrumb" className="flex min-w-0 flex-1 items-center gap-2">
        <Link
          href="/"
          title="Return to BranchBox Home"
          className="inline-flex shrink-0 items-center rounded px-1 py-1 transition-colors duration-100 hover:bg-[#F1F5F9] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
        >
          <BrandLogo />
        </Link>

        {session && (
          <>
            <span className="select-none font-mono text-[12px] font-medium text-[#CBD5E1]" aria-hidden="true">
              /
            </span>

            <div className="group inline-flex min-w-0 items-center gap-1.5">
              <span
                title={displayRepoTitle}
                className="inline-flex h-7 min-w-0 items-center truncate rounded px-2 text-[13px] font-medium text-[#111827] hover:bg-[#F1F5F9]"
              >
                <span className="truncate">{displayRepoTitle}</span>
              </span>
              {isUploadSession ? (
                <span className="shrink-0 rounded-[4px] border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                  local upload
                </span>
              ) : (
                <>
                  {session.repo_url.startsWith("https://") && (
                    <a
                      href={session.repo_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-label="Open repository on GitHub"
                      title={`Open ${session.repo_url} on GitHub`}
                      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-[#64748B] opacity-0 transition-opacity duration-100 hover:bg-[#F1F5F9] hover:text-[#111827] focus-visible:opacity-100 group-hover:opacity-100"
                    >
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  )}
                  <button
                    type="button"
                    onClick={handleCopyRepoUrl}
                    aria-label="Copy repository URL"
                    title={copiedRepo ? "Copied repository URL" : "Copy repository URL"}
                    className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-[#64748B] opacity-0 transition-opacity duration-100 hover:bg-[#F1F5F9] hover:text-[#111827] focus-visible:opacity-100 group-hover:opacity-100"
                  >
                    {copiedRepo ? (
                      <Check className="h-3 w-3 text-[#22C55E]" />
                    ) : (
                      <Copy className="h-3 w-3" />
                    )}
                  </button>
                </>
              )}
            </div>

            <span className="select-none font-mono text-[12px] font-medium text-[#CBD5E1]" aria-hidden="true">
              /
            </span>

            {isMultiBranch && compareDisplayBranch ? (
              <span
                role="status"
                className={`inline-flex h-6 max-w-[290px] shrink-0 items-center gap-2 rounded-md border px-2 ${statusMeta.pillClass}`}
              >
                <span className="truncate font-mono text-[12px] font-medium text-[#111827]">
                  {session.base_branch}
                </span>
                <span className="text-[12px] font-medium text-[#64748B]">vs</span>
                <span className="truncate font-mono text-[12px] font-medium text-[#111827]">
                  {compareDisplayBranch}
                </span>
                {session.instances.length > 2 && (
                  <span className="font-mono text-[11px] text-[#64748B]">
                    +{session.instances.length - 2}
                  </span>
                )}
                <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${statusMeta.dotClass}`} aria-hidden="true" />
                <span className={`hidden text-[11px] font-medium sm:inline ${statusMeta.textClass}`}>
                  {statusMeta.label}
                </span>
              </span>
            ) : (
              <span
                role="status"
                className={`inline-flex h-6 shrink-0 items-center gap-2 rounded-md border px-2 ${statusMeta.pillClass}`}
              >
                <span className="max-w-[140px] truncate font-mono text-[12px] font-medium text-[#111827]">
                  {session.base_branch}
                </span>
                <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${statusMeta.dotClass}`} aria-hidden="true" />
                <span className={`text-[12px] font-medium ${statusMeta.textClass}`}>
                  {statusMeta.label}
                </span>
              </span>
            )}
          </>
        )}
      </nav>

      {/* Right — High-Frequency Session Controls */}
      <div className="flex shrink-0 items-center gap-2">
        {showCompareTabs && (
          <div className="hidden items-center rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-0.5 lg:inline-flex">
            <button
              type="button"
              onClick={() => onViewModeChange("split")}
              className={`inline-flex h-6 items-center gap-1 rounded-[4px] px-2 text-[11px] font-medium transition-colors duration-100 ${
                viewMode === "split"
                  ? "bg-[#FFFFFF] text-[#0E7490]"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <Columns2 className="h-3 w-3" />
              <span>{isMultiBranch ? "Live Split" : "Preview"}</span>
            </button>
            <button
              type="button"
              disabled={isUploadSession}
              onClick={() => {
                if (!isUploadSession) onViewModeChange("diff");
              }}
              title={
                isUploadSession
                  ? "Git branch comparison is available for repository sessions"
                  : "Inspect code diff"
              }
              className={`inline-flex h-6 items-center gap-1 rounded-[4px] px-2 text-[11px] font-medium transition-colors duration-100 disabled:cursor-not-allowed disabled:opacity-45 ${
                viewMode === "diff"
                  ? "bg-[#FFFFFF] text-[#0E7490]"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <FileDiff className="h-3 w-3" />
              <span>Code Diff</span>
            </button>
            {isMultiBranch ? (
              <>
                <button
                  type="button"
                  onClick={() => onViewModeChange("runtime")}
                  className={`inline-flex h-6 items-center gap-1 rounded-[4px] px-2 text-[11px] font-medium transition-colors duration-100 ${
                    viewMode === "runtime"
                      ? "bg-[#FFFFFF] text-[#0E7490]"
                      : "text-[#64748B] hover:text-[#111827]"
                  }`}
                >
                  <Activity className="h-3 w-3" />
                  <span>Runtime</span>
                  {unreadDivergences > 0 && (
                    <span className="rounded-full bg-[#0891B2] px-1.5 font-mono text-[9.5px] font-semibold text-[#FFFFFF]">
                      {unreadDivergences}
                    </span>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => onViewModeChange("split_runtime")}
                  className={`inline-flex h-6 items-center gap-1 rounded-[4px] px-2 text-[11px] font-medium transition-colors duration-100 ${
                    viewMode === "split_runtime"
                      ? "bg-[#FFFFFF] text-[#0E7490]"
                      : "text-[#64748B] hover:text-[#111827]"
                  }`}
                >
                  <LayoutGrid className="h-3 w-3" />
                  <span>Split + Runtime</span>
                </button>
              </>
            ) : (
              <button
                type="button"
                onClick={() => onViewModeChange("both")}
                className={`inline-flex h-6 items-center gap-1 rounded-[4px] px-2 text-[11px] font-medium transition-colors duration-100 ${
                  viewMode === "both"
                    ? "bg-[#FFFFFF] text-[#0E7490]"
                    : "text-[#64748B] hover:text-[#111827]"
                }`}
              >
                <LayoutGrid className="h-3 w-3" />
                <span>Preview + Diff</span>
              </button>
            )}
          </div>
        )}

        {/* Compact Session Timer Pill */}
        {session && (
          <div
            title={
              session.max_expires_at
                ? `Idle TTL ${isStopped ? "00:00" : idleCountdown} · max ${
                    isStopped ? "00:00" : maxCountdown
                  }`
                : "Activity-aware idle expiration timer"
            }
            className="group inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] px-2"
          >
            <Clock className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
            <span className="font-mono text-[12px] font-medium tabular-nums text-[#111827]">
              {isStopped ? "00:00" : idleCountdown}
            </span>
            <button
              type="button"
              onClick={() => void handleExtend()}
              disabled={isStopped || isExtending || atMaxCap}
              aria-label="Extend idle TTL by 15 minutes"
              title={
                atMaxCap
                  ? "Session has reached maximum lifetime ceiling"
                  : session.max_expires_at
                  ? `Extend TTL +15m (max ${maxCountdown})`
                  : "Extend session by 15 minutes"
              }
              className="ml-0.5 inline-flex h-5 items-center rounded bg-[#ECFEFF] px-1 font-mono text-[11px] text-[#0E7490] transition-colors duration-100 hover:bg-[#F1F5F9] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:bg-transparent disabled:text-[#64748B]/50"
            >
              <span>{isExtending ? "..." : "+15m"}</span>
            </button>
          </div>
        )}

        {/* Synced Viewport Switcher in Compare Mode */}
        {isMultiBranch && (
          <ViewportSwitcher
            viewport={viewport}
            customWidthPx={customWidthPx}
            onChange={onViewportChange}
            synced
          />
        )}

        {/* Compare Ghost Button */}
        {session && !isMultiBranch && !isStopped && (
          <button
            type="button"
            disabled={isUploadSession}
            onClick={() => {
              if (!isUploadSession) onToggleCompare();
            }}
            aria-pressed={!isUploadSession && compareOpen}
            title={
              isUploadSession
                ? "Git branch comparison is available for repository sessions"
                : "Compare with another branch"
            }
            className={`inline-flex h-7 items-center gap-1.5 rounded-md border px-2 text-[13px] font-medium transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:opacity-45 ${
              compareOpen && !isUploadSession
                ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                : "border-transparent text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
            }`}
          >
            <Columns2 className="h-4 w-4" aria-hidden="true" />
            <span className="hidden sm:inline">Compare</span>
          </button>
        )}

        <ShareSnapshotButton sessionId={sessionId} disabled={!session} />

        {/* Production Deploy Button (persistent workspaces) */}
        {project && onOpenDeployments && (
          <button
            type="button"
            onClick={onOpenDeployments}
            title="Production deploys, custom domains, and scale-to-zero hosting"
            className="inline-flex h-7 items-center gap-1.5 rounded-md border border-[#0891B2] bg-[#ECFEFF] px-2.5 text-[12px] font-medium text-[#0E7490] transition-colors duration-100 hover:bg-[#CFFAFE] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
          >
            <Rocket className="h-3.5 w-3.5 text-[#0891B2]" aria-hidden="true" />
            <span>Deploy</span>
          </button>
        )}

        {/* Subtle Vertical Divider */}
        <div className="mx-1 h-4 w-px bg-[#E5E7EB]" aria-hidden="true" />

        {/* Stop Outline Button */}
        {session && !isStopped && (
          <button
            type="button"
            onClick={() => void onStopSession()}
            disabled={isStopping || isExiting}
            title="Stop sandbox containers"
            className="inline-flex h-7 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-3 text-[13px] font-medium text-[#111827] transition-colors duration-100 hover:border-[#FCA5A5] hover:bg-[#FEF2F2]/60 hover:text-[#DC2626] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:opacity-50"
          >
            <CircleStop className="h-4 w-4 text-[#DC2626]" aria-hidden="true" />
            <span>{isStopping ? "Stopping..." : "Stop"}</span>
          </button>
        )}

        {user !== undefined && (
          <AccountMenu
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
            compact
            showDashboardLink={false}
          />
        )}

        {/* Overflow Menu */}
        <div ref={menuContainerRef} className="relative">
          <button
            type="button"
            onClick={() => setMenuOpen((v) => !v)}
            aria-label="Session overflow menu"
            aria-expanded={menuOpen}
            aria-haspopup="menu"
            title="More workspace actions"
            className={`inline-flex h-7 w-7 items-center justify-center rounded-md transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
              menuOpen
                ? "bg-[#ECFEFF] text-[#0E7490]"
                : "text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
            }`}
          >
            <MoreHorizontal className="h-4 w-4" aria-hidden="true" />
          </button>

          {menuOpen && (
            <div
              role="menu"
              aria-label="Session actions"
              className="absolute right-0 top-full z-50 mt-1 w-52 rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] py-1 shadow-sm"
            >
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  void onManualRefresh();
                }}
                disabled={isRefreshing}
                className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9] disabled:opacity-50"
              >
                <RefreshCw
                  className={`h-3.5 w-3.5 text-[#64748B] ${
                    isRefreshing ? "animate-spin text-[#0891B2]" : ""
                  }`}
                  aria-hidden="true"
                />
                <span>Refresh Session</span>
              </button>

              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  onOpenNewRepo();
                }}
                className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9]"
              >
                <FolderPlus className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                <span>New Repo / Upload</span>
              </button>

              {onOpenRetryOverrides && session && (
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setMenuOpen(false);
                    onOpenRetryOverrides();
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9]"
                >
                  <SlidersHorizontal className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  <span>Retry with Overrides</span>
                </button>
              )}

              {onRelaunchRepo && session && !isUploadSession && (
                <button
                  type="button"
                  role="menuitem"
                  disabled={isRelaunching}
                  onClick={() => {
                    setMenuOpen(false);
                    void onRelaunchRepo();
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9] disabled:opacity-50"
                >
                  <RotateCcw
                    className={`h-3.5 w-3.5 text-[#64748B] ${
                      isRelaunching ? "animate-spin text-[#0891B2]" : ""
                    }`}
                    aria-hidden="true"
                  />
                  <span>{isRelaunching ? "Relaunching..." : "Relaunch Repo"}</span>
                </button>
              )}

              {isMultiBranch && onToggleSplitOrientation && (
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setMenuOpen(false);
                    onToggleSplitOrientation();
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9]"
                >
                  {splitOrientation === "horizontal" ? (
                    <Rows2 className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  ) : (
                    <Columns2 className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  )}
                  <span>
                    {splitOrientation === "horizontal"
                      ? "Stack Panes Vertically"
                      : "Side-by-Side Panes"}
                  </span>
                </button>
              )}

              {session && !isUploadSession && !isMultiBranch && activeCompareRef && !isStopped && (
                <button
                  type="button"
                  role="menuitem"
                  disabled={compareActionLoading}
                  onClick={() => {
                    setMenuOpen(false);
                    void onLaunchSideBySide(activeCompareRef);
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#0E7490] transition-colors hover:bg-[#ECFEFF] disabled:opacity-50"
                >
                  <Play className="h-3.5 w-3.5" aria-hidden="true" />
                  <span className="truncate">
                    {compareActionLoading
                      ? "Launching..."
                      : `Run ${activeCompareRef} Live`}
                  </span>
                </button>
              )}

              {session && !isMultiBranch && !isStopped && (
                <button
                  type="button"
                  role="menuitem"
                  disabled={isUploadSession}
                  title={
                    isUploadSession
                      ? "Git branch comparison is available for repository sessions"
                      : "Compare branches"
                  }
                  onClick={() => {
                    if (isUploadSession) return;
                    setMenuOpen(false);
                    onToggleCompare();
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9] disabled:cursor-not-allowed disabled:opacity-45 sm:hidden"
                >
                  <GitCompare className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  <span>Compare Branches</span>
                </button>
              )}

              <div className="my-1 border-t border-[#E5E7EB]" aria-hidden="true" />

              {user !== undefined && (
                <Link
                  href="/dashboard"
                  role="menuitem"
                  onClick={() => setMenuOpen(false)}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9]"
                >
                  <FolderGit2 className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  <span>My Projects</span>
                </Link>
              )}

              {project && onOpenSecrets && (
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setMenuOpen(false);
                    onOpenSecrets();
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9]"
                >
                  <KeyRound className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  <span>Env Secrets</span>
                </button>
              )}

              {project && onSleepProject && project.workspace_status !== "sleeping" && (
                <button
                  type="button"
                  role="menuitem"
                  disabled={isPuttingToSleep}
                  onClick={() => {
                    setMenuOpen(false);
                    void onSleepProject();
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#111827] transition-colors hover:bg-[#F1F5F9] disabled:opacity-50"
                >
                  <Moon className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
                  <span>{isPuttingToSleep ? "Sleeping..." : "Sleep Workspace"}</span>
                </button>
              )}

              {!project &&
                !isUploadSession &&
                isGitHubAccountUser(user) &&
                onSaveAsPersistentProject && (
                  <button
                    type="button"
                    role="menuitem"
                    disabled={isSavingPersistentProject}
                    onClick={() => {
                      setMenuOpen(false);
                      void onSaveAsPersistentProject();
                    }}
                    className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#0891B2] transition-colors hover:bg-[#ECFEFF] disabled:opacity-50"
                  >
                    <Bookmark className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>
                      {isSavingPersistentProject
                        ? "Saving Project..."
                        : "Save as Persistent Project"}
                    </span>
                  </button>
                )}

              <button
                type="button"
                role="menuitem"
                disabled={isExiting || isStopping}
                onClick={() => {
                  setMenuOpen(false);
                  void onExitRepo();
                }}
                className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[12px] font-medium text-[#DC2626] transition-colors hover:bg-[#F1F5F9] disabled:opacity-50"
              >
                <LogOut className="h-3.5 w-3.5 text-[#DC2626]" aria-hidden="true" />
                <span>{isExiting ? "Exiting..." : "Exit Repo"}</span>
              </button>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}
