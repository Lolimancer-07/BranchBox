"use client";

import { Suspense, useCallback, useEffect, useState } from "react";
import dynamic from "next/dynamic";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import {
  AlertTriangle,
  ArrowLeft,
  Columns2,
  FileDiff,
  FolderPlus,
  GitCompare,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { AuthGate } from "../../../components/AuthGate";
import { BrandLogo } from "../../../components/BrandLogo";
import { ErrorBoundary } from "../../../components/ErrorBoundary";
import { MultiBranchLogDrawer } from "../../../components/MultiBranchLogDrawer";
import ManualDeployConfigForm from "../../../components/ManualDeployConfigForm";
import {
  createEmptyManualDraft,
  manualDraftToConfig,
  manualDraftToSessionOverrides,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
} from "../../../components/ManualDeployPresets";
import { PreviewToolbar } from "../../../components/PreviewToolbar";
import { ResizableSplit } from "../../../components/ResizableSplit";
import { SplitPreviewWorkspace } from "../../../components/SplitPreviewWorkspace";
import { WorkspaceTopBar } from "../../../components/WorkspaceTopBar";
import {
  AuthConfigResponse,
  AuthUserResponse,
  BranchInstance,
  IdeLayoutMode,
} from "../../../components/types";
import { useSessionWorkspace } from "../../../hooks/useSessionWorkspace";
import { apiFetch } from "../../../lib/auth-client";
import { mark } from "../../../lib/perf";
import { ViewportMode } from "../../../lib/workspace-format";

const RepoForm = dynamic(
  () => import("../../../components/RepoForm").then((mod) => mod.RepoForm),
  { loading: () => <p role="status" className="text-xs text-[#52525B]">Loading launcher…</p> }
);

const RuntimeDiffPanel = dynamic(
  () => import("../../../components/RuntimeDiffPanel").then((mod) => mod.RuntimeDiffPanel),
  { loading: () => <p role="status" className="p-6 text-xs text-[#52525B]">Loading runtime diff…</p> }
);

const ProjectSecretsModal = dynamic(
  () => import("../../../components/ProjectSecretsModal"),
  { ssr: false, loading: () => null }
);

const ProjectDeploymentsModal = dynamic(
  () => import("../../../components/ProjectDeploymentsModal"),
  { ssr: false, loading: () => null }
);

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

const WorkspaceIdeWorkbench = dynamic(
  () =>
    import("../../../components/ide/WorkspaceIdeWorkbench").then(
      (mod) => mod.WorkspaceIdeWorkbench
    ),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-full items-center justify-center bg-[#FFFFFF] p-6 text-xs text-[#64748B]">
        Loading code editor…
      </div>
    ),
  }
);

export default function SessionWorkspacePage() {
  return (
    <ErrorBoundary>
      <AuthGate>
        {({ user, onLogout, authConfig }) => (
          <Suspense
            fallback={
              <div className="flex h-screen items-center justify-center bg-[#F8FAFC] text-xs text-[#64748B]">
                Loading workspace...
              </div>
            }
          >
            <SessionWorkspaceView
              user={user}
              authConfig={authConfig}
              onLogout={onLogout}
            />
          </Suspense>
        )}
      </AuthGate>
    </ErrorBoundary>
  );
}

function SessionWorkspaceView({
  user,
  authConfig,
  onLogout,
}: {
  user: AuthUserResponse;
  authConfig: AuthConfigResponse | null;
  onLogout: () => Promise<void>;
}) {
  const params = useParams<{ id: string }>();
  const searchParams = useSearchParams();
  const router = useRouter();
  const sessionId = params.id;
  const projectQueryId = searchParams.get("project");
  const ideFile = searchParams.get("file") || undefined;
  const ideLine = searchParams.get("line") ? parseInt(searchParams.get("line") || "0", 10) : undefined;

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
    isUploadSession,
    activeCompareRef,
    showCompareTabs,
    hasSecondaryApi,
    canReplay,
    availableCompareBranches,
    fetchSession,
    fetchDiff,
    appendDelta,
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
    activeProjectId,
    project,
    setProject,
    isWakingProject,
    projectError,
    gitStatus,
    isPuttingToSleep,
    isSavingPersistentProject,
    refreshGitStatus,
    handleWakeProject,
    handleSleepProject,
    handleSaveAsPersistentProject,
  } = useSessionWorkspace(
    sessionId,
    { projectId: projectQueryId, ideFile, ideLine }
  );

  useEffect(() => {
    mark("workspace-mount");
  }, []);

  const [newRepoOpen, setNewRepoOpen] = useState(false);
  const [secretsModalOpen, setSecretsModalOpen] = useState(false);
  const [deployModalOpen, setDeployModalOpen] = useState(false);
  const [stopCurrentOnNewRepo, setStopCurrentOnNewRepo] = useState(false);
  const [retryModalOpen, setRetryModalOpen] = useState(false);
  const [retryDraft, setRetryDraft] = useState<ManualDeployConfigDraft>(() =>
    createEmptyManualDraft({
      runtime: "node20",
      install_command: "npm ci || npm install",
      start_command: "npm run dev || npm start",
      app_port: 3000,
    })
  );
  const [retryValidationError, setRetryValidationError] = useState<string | null>(null);

  const [viewport, setViewport] = useState<ViewportMode>("full");
  const [ideMode, setIdeMode] = useState<IdeLayoutMode>(() => (ideFile ? "split" : "preview"));
  const [trackedIdeFile, setTrackedIdeFile] = useState<string | undefined>(ideFile);
  if (ideFile !== trackedIdeFile) {
    setTrackedIdeFile(ideFile);
    if (ideFile && ideMode === "preview") {
      setIdeMode("split");
    }
  }
  const [customWidthPx, setCustomWidthPx] = useState<number>(960);
  const [splitOrientation, setSplitOrientation] = useState<"horizontal" | "vertical">("horizontal");
  const [splitPercent, setSplitPercent] = useState<number>(50);
  const [reloadNonceByBranch, setReloadNonceByBranch] = useState<Record<string, number>>({});
  const [restartingByBranch, setRestartingByBranch] = useState<Record<string, boolean>>({});

  useEffect(() => {
    const onShortcut = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "`") {
        e.preventDefault();
        setDrawerTab((prev) => (prev === "terminal" ? "logs" : "terminal"));
      }
    };
    window.addEventListener("keydown", onShortcut);
    return () => window.removeEventListener("keydown", onShortcut);
  }, [setDrawerTab]);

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

  const handleReloadBranch = useCallback((branchSlug: string) => {
    setReloadNonceByBranch((prev) => ({
      ...prev,
      [branchSlug]: (prev[branchSlug] ?? 0) + 1,
    }));
  }, []);

  const handleRestartBranchAction = useCallback(
    async (branchSlug: string) => {
      setRestartingByBranch((prev) => ({ ...prev, [branchSlug]: true }));
      try {
        await handleRestartBranch(branchSlug);
        handleReloadBranch(branchSlug);
      } finally {
        setRestartingByBranch((prev) => ({ ...prev, [branchSlug]: false }));
      }
    },
    [handleRestartBranch, handleReloadBranch]
  );

  const openRetryWithOverrides = (instance?: BranchInstance) => {
    setRetryError(null);
    setRetryValidationError(null);
    const saved = session?.manual_config;
    const savedEnv: Record<string, string> = {};
    if (saved?.env_vars) {
      if (Array.isArray(saved.env_vars)) {
        for (const item of saved.env_vars) {
          if (item?.key) savedEnv[item.key] = item.value ?? "";
        }
      } else {
        Object.assign(savedEnv, saved.env_vars);
      }
    }
    setRetryDraft(
      createEmptyManualDraft({
        runtime: saved?.runtime ?? "node20",
        branch: saved?.branch ?? instance?.branch_name ?? session?.base_branch ?? "main",
        source_mode: saved?.source_mode ?? "git",
        root_directory:
          saved?.root_directory ??
          session?.override_root_subdir ??
          (instance?.detected_stack?.root_subdir && instance.detected_stack.root_subdir !== "."
            ? instance.detected_stack.root_subdir
            : "."),
        install_command: saved?.install_command ?? "npm ci || npm install",
        build_command: saved?.build_command ?? "",
        start_command: saved?.start_command ?? "npm run dev || npm start",
        output_directory: saved?.output_directory ?? "",
        dockerfile_path: saved?.dockerfile_path ?? "Dockerfile",
        app_port:
          saved?.app_port ??
          instance?.detected_upstream_port ??
          instance?.detected_stack?.primary_web_port ??
          3000,
        healthcheck_path: saved?.healthcheck_path ?? "/",
        env_vars: savedEnv,
      })
    );
    setRetryModalOpen(true);
  };

  const handleSubmitRetryOverrides = async () => {
    const err = validateManualDeployDraft(retryDraft);
    if (err) {
      setRetryValidationError(err);
      return;
    }
    setRetryValidationError(null);
    const cfg = manualDraftToConfig(retryDraft);
    const overrides = manualDraftToSessionOverrides(retryDraft);
    const ok = await handleRetrySession(overrides, null, cfg);
    if (ok) {
      setRetryModalOpen(false);
    }
  };

  if (
    (sessionError || projectError) &&
    !session &&
    !isWakingProject &&
    !(projectQueryId && !project && !projectError)
  ) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center bg-[#F8FAFC] p-6">
        <div className="w-full max-w-md rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-6 text-center shadow-sm">
          <BrandLogo className="mb-4" />
          <h1 className="text-sm font-semibold text-[#111827]">Session Unavailable</h1>
          <p className="mt-2 text-xs text-[#DC2626]">{projectError || sessionError}</p>
          <button
            type="button"
            onClick={() => router.push("/")}
            className="mt-4 inline-flex items-center gap-1.5 rounded-md bg-[#0891B2] px-4 py-2 text-xs font-medium text-[#FFFFFF] hover:bg-[#0E7490]"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to BranchBox
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-[#FFFFFF] text-[#111827]">
      <WorkspaceTopBar
        sessionId={sessionId}
        session={session}
        activeCompareRef={activeCompareRef}
        isMultiBranch={isMultiBranch}
        showCompareTabs={showCompareTabs}
        viewMode={viewMode}
        onViewModeChange={setViewMode}
        unreadDivergences={unreadDivergences}
        compareOpen={compareOpen}
        onToggleCompare={handleToggleCompare}
        onLaunchSideBySide={handleLaunchSideBySide}
        compareActionLoading={compareActionLoading}
        onExtendSession={handleExtendSession}
        onStopSession={handleStopSession}
        onExitRepo={handleExitRepo}
        onOpenNewRepo={() => setNewRepoOpen(true)}
        onManualRefresh={handleManualRefresh}
        onOpenRetryOverrides={() =>
          openRetryWithOverrides(
            session?.instances.find((i) => i.status === "failed") ?? session?.instances[0]
          )
        }
        onRelaunchRepo={handleRelaunchRepo}
        isRelaunching={isRelaunching}
        isStopping={isStopping}
        isExiting={isExiting}
        isRefreshing={isRefreshing}
        viewport={viewport}
        customWidthPx={customWidthPx}
        onViewportChange={setViewport}
        splitOrientation={splitOrientation}
        onToggleSplitOrientation={() =>
          setSplitOrientation((prev) => (prev === "horizontal" ? "vertical" : "horizontal"))
        }
        user={user}
        authConfig={authConfig}
        onLogout={onLogout}
        project={project}
        onOpenSecrets={() => setSecretsModalOpen(true)}
        onOpenDeployments={() => setDeployModalOpen(true)}
        onSleepProject={handleSleepProject}
        isPuttingToSleep={isPuttingToSleep}
        onSaveAsPersistentProject={handleSaveAsPersistentProject}
        isSavingPersistentProject={isSavingPersistentProject}
      />

      {session && (
        <PreviewToolbar
          session={session}
          instances={session.instances}
          viewport={viewport}
          customWidthPx={customWidthPx}
          onViewportChange={setViewport}
          onReloadBranch={handleReloadBranch}
          onRestartBranch={handleRestartBranchAction}
          restartingByBranch={restartingByBranch}
          onExtendSession={handleExtendSession}
          splitPercent={splitPercent}
          splitOrientation={splitOrientation}
          gitStatus={gitStatus}
          isPersistentProject={Boolean(activeProjectId)}
          ideMode={ideMode}
          onIdeModeChange={(nextMode) => {
            setIdeMode(nextMode);
            if (viewMode !== "split") {
              setViewMode("split");
            }
          }}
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
              ? "border-[#FECACA] bg-[#FEF2F2] text-[#DC2626]"
              : "border-[#E5E7EB] bg-[#F8FAFC] text-[#64748B]"
          }`}
        >
          <span className="font-medium">
            {relaunchError
              ? relaunchError
              : session.status === "stopped"
              ? isUploadSession
                ? "This local upload sandbox is stopped and all containers are cleaned up."
                : "This repository sandbox is stopped and all containers are cleaned up."
              : isUploadSession
              ? "This local upload sandbox failed to start. Check the logs below or retry with overrides."
              : "This repository sandbox failed to start. Check the logs below or relaunch."}
          </span>
          <div className="flex flex-wrap items-center gap-2">
            {(!isUploadSession || session.status === "failed") && (
              <button
                type="button"
                onClick={() => openRetryWithOverrides(session.instances.find((i) => i.status === "failed"))}
                className="inline-flex h-7 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2]"
              >
                <SlidersHorizontal className="h-3 w-3" />
                <span>Retry with Overrides</span>
              </button>
            )}
            {isUploadSession ? (
              <button
                type="button"
                onClick={() => setNewRepoOpen(true)}
                className="inline-flex h-7 items-center gap-1.5 rounded-md bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490]"
              >
                <FolderPlus className="h-3 w-3" />
                <span>Re-upload Folder</span>
              </button>
            ) : (
              <button
                type="button"
                onClick={() => void handleRelaunchRepo()}
                disabled={isRelaunching}
                className="inline-flex h-7 items-center gap-1.5 rounded-md bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
              >
                <RotateCcw className={`h-3 w-3 ${isRelaunching ? "animate-spin" : ""}`} />
                <span>{isRelaunching ? "Relaunching..." : "Relaunch Repo"}</span>
              </button>
            )}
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

      {compareOpen && session && !isMultiBranch && !isUploadSession && (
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
        {isWakingProject && (!session || session.status === "stopped") ? (
          <div className="flex flex-1 items-center justify-center bg-[#F8FAFC] p-6">
            <div className="w-full max-w-md rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-5 shadow-sm">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <span className="h-2.5 w-2.5 animate-pulse rounded-full bg-[#0891B2]" />
                  <h2 className="text-sm font-semibold text-[#111827]">
                    Waking workspace...
                  </h2>
                </div>
                <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                  persistent
                </span>
              </div>
              <p className="mt-2 text-xs text-[#64748B]">
                Reattaching <code className="font-mono text-[#111827]">{project?.workspace_volume_name || "/workspace"}</code> and booting isolated container for{" "}
                <span className="font-medium text-[#111827]">
                  {project?.name || "your project"}
                </span>
                . Your saved files and <code className="font-mono text-[#111827]">tmux</code> history remain intact.
              </p>
            </div>
          </div>
        ) : !session ? (
          <div className="flex flex-1 items-center justify-center bg-[#F4F4F5] text-xs text-[#52525B]">
            Loading session {sessionId}...
          </div>
        ) : viewMode === "split" ? (
          activeProjectId && session.instances.length === 1 && ideMode === "code" ? (
            <WorkspaceIdeWorkbench
              projectId={activeProjectId}
              workspaceStatus={project?.workspace_status ?? session.status}
              onFileSaved={() => void refreshGitStatus()}
              onWakeProject={handleWakeProject}
              isWakingProject={isWakingProject}
              ideFile={ideFile}
              ideLine={ideLine}
            />
          ) : activeProjectId && session.instances.length === 1 && ideMode === "split" ? (
            <ResizableSplit
              direction="horizontal"
              initialPercent={50}
              minPercent={28}
              maxPercent={72}
              first={
                <WorkspaceIdeWorkbench
                  projectId={activeProjectId}
                  workspaceStatus={project?.workspace_status ?? session.status}
                  onFileSaved={() => void refreshGitStatus()}
                  onWakeProject={handleWakeProject}
                  isWakingProject={isWakingProject}
                  ideFile={ideFile}
                  ideLine={ideLine}
                />
              }
              second={
                <SplitPreviewWorkspace
                  instances={session.instances}
                  latestLogsByBranch={latestLogsByBranch}
                  onRetryWithOverrides={openRetryWithOverrides}
                  viewport={viewport}
                  customWidthPx={customWidthPx}
                  onViewportChange={setViewport}
                  onCustomWidthChange={setCustomWidthPx}
                  reloadNonceByBranch={reloadNonceByBranch}
                  orientation={splitOrientation}
                  splitPercent={splitPercent}
                  onSplitPercentChange={setSplitPercent}
                />
              }
            />
          ) : (
            <SplitPreviewWorkspace
              instances={session.instances}
              latestLogsByBranch={latestLogsByBranch}
              onRetryWithOverrides={openRetryWithOverrides}
              viewport={viewport}
              customWidthPx={customWidthPx}
              onViewportChange={setViewport}
              onCustomWidthChange={setCustomWidthPx}
              reloadNonceByBranch={reloadNonceByBranch}
              orientation={splitOrientation}
              splitPercent={splitPercent}
              onSplitPercentChange={setSplitPercent}
            />
          )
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
                onRetryWithOverrides={openRetryWithOverrides}
                viewport={viewport}
                customWidthPx={customWidthPx}
                onViewportChange={setViewport}
                onCustomWidthChange={setCustomWidthPx}
                reloadNonceByBranch={reloadNonceByBranch}
                orientation={splitOrientation}
                splitPercent={splitPercent}
                onSplitPercentChange={setSplitPercent}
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
                onRetryWithOverrides={openRetryWithOverrides}
                viewport={viewport}
                customWidthPx={customWidthPx}
                onViewportChange={setViewport}
                onCustomWidthChange={setCustomWidthPx}
                reloadNonceByBranch={reloadNonceByBranch}
                orientation={splitOrientation}
                splitPercent={splitPercent}
                onSplitPercentChange={setSplitPercent}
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

              <ManualDeployConfigForm
                title="Manual Retry Configuration"
                value={retryDraft}
                onChange={(next) => {
                  setRetryDraft(next);
                  setRetryValidationError(validateManualDeployDraft(next));
                }}
                showBranch={false}
                showSourceMode={false}
                showEnvVars={true}
                compact
                validationError={retryValidationError}
              />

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
                    Stop current sandbox (
                    <code className="font-mono text-[11px]">
                      {isUploadSession
                        ? session.project_name || session.repo_name
                        : `${session.owner}/${session.repo_name}`}
                    </code>
                    ) when launching
                  </span>
                </label>
              )}
            </div>
          </div>
        </div>
      )}

      {secretsModalOpen && (project || activeProjectId) && (
        <ProjectSecretsModal
          projectId={project?.id ?? activeProjectId ?? ""}
          projectName={project?.name ?? session?.repo_name ?? "Project"}
          workspaceStatus={project?.workspace_status ?? session?.status}
          isOpen={true}
          onClose={() => setSecretsModalOpen(false)}
          onSecretsChanged={(count) => {
            setProject((prev) => (prev ? { ...prev, secret_count: count } : prev));
          }}
          onRestartRequired={async () => {
            const firstBranch = session?.instances[0]?.branch_name;
            if (firstBranch && session?.status === "running") {
              await handleRestartBranchAction(firstBranch);
            }
          }}
        />
      )}

      {deployModalOpen && (project || activeProjectId) && (
        <ProjectDeploymentsModal
          projectId={project?.id ?? activeProjectId ?? ""}
          projectName={project?.name ?? session?.repo_name ?? "Project"}
          defaultBranch={project?.default_branch ?? session?.base_branch ?? "main"}
          isOpen={true}
          onClose={() => setDeployModalOpen(false)}
        />
      )}
    </div>
  );
}
