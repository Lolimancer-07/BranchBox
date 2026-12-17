"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  Check,
  CheckCircle2,
  ClipboardCopy,
  Code2,
  ExternalLink,
  GitBranch,
  KeyRound,
  Loader2,
  RefreshCw,
  Rocket,
  RotateCcw,
  Settings2,
} from "lucide-react";

import AccountMenu from "./AccountMenu";
import { BrandLogo } from "./BrandLogo";
import ProjectSecretsModal from "./ProjectSecretsModal";
import ManualDeployConfigForm from "./ManualDeployConfigForm";
import {
  createEmptyManualDraft,
  manualDraftToConfig,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
} from "./ManualDeployPresets";
import { copyTextToClipboard } from "../lib/clipboard";
import {
  getDeploymentDetail,
  getProject,
  promoteDeployment,
  subscribeDeploymentStream,
  triggerProjectDeploy,
  updateProject,
  wakeProject,
} from "../lib/projects-client";
import type {
  AuthConfigResponse,
  AuthUserResponse,
  DeploymentDetailResponse,
  DeploymentReleaseResponse,
  ManualRuntime,
  ProjectResponse,
  SourceMode,
} from "./types";

const STAGE_STEPS: Array<{ id: string; label: string }> = [
  { id: "cloning", label: "Cloning" },
  { id: "detecting", label: "Detecting" },
  { id: "installing", label: "Installing" },
  { id: "building", label: "Building" },
  { id: "migrating", label: "Migrating" },
  { id: "starting", label: "Healthcheck" },
  { id: "verifying", label: "Verifying" },
  { id: "live", label: "Live" },
];

function stageIndex(stage: string | undefined): number {
  const norm = (stage || "queued").toLowerCase();
  if (norm === "queued") return 0;
  const idx = STAGE_STEPS.findIndex((s) => s.id === norm);
  return idx >= 0 ? idx : 0;
}

function StatusBadge({ status }: { status: string }) {
  const norm = status.toLowerCase();
  if (norm === "live") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#BBF7D0] bg-[#F0FDF4] px-2.5 py-0.5 text-xs font-medium text-[#15803D]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#16A34A]" />
        Live
      </span>
    );
  }
  if (norm === "building" || norm === "starting" || norm === "pending") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#A5F3FC] bg-[#ECFEFF] px-2.5 py-0.5 text-xs font-medium text-[#0E7490]">
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#0891B2]" />
        {norm.charAt(0).toUpperCase() + norm.slice(1)}
      </span>
    );
  }
  if (norm === "failed") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#FECACA] bg-[#FEF2F2] px-2.5 py-0.5 text-xs font-medium text-[#DC2626]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#DC2626]" />
        Failed
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E5E7EB] bg-[#F8FAFC] px-2.5 py-0.5 text-xs font-medium text-[#64748B]">
      <span className="h-1.5 w-1.5 rounded-full bg-[#94A3B8]" />
      {norm.charAt(0).toUpperCase() + norm.slice(1)}
    </span>
  );
}

interface DeploymentDetailViewProps {
  user: AuthUserResponse;
  authConfig?: AuthConfigResponse | null;
  onLogout: () => Promise<void> | void;
  projectId: string;
  deployId: string;
  initialDetail?: DeploymentDetailResponse | null;
  initialProject?: ProjectResponse | null;
  onNavigate?: (path: string) => void;
}

export default function DeploymentDetailView({
  user,
  authConfig,
  onLogout,
  projectId,
  deployId,
  initialDetail = null,
  initialProject = null,
  onNavigate,
}: DeploymentDetailViewProps) {
  const router = useRouter();
  const navigate = useCallback(
    (path: string) => {
      if (onNavigate) {
        onNavigate(path);
        return;
      }
      router.push(path);
    },
    [onNavigate, router]
  );

  const [detail, setDetail] = useState<DeploymentDetailResponse | null>(
    initialDetail
  );
  const [project, setProject] = useState<ProjectResponse | null>(
    initialProject
  );
  const [logs, setLogs] = useState<string[]>(initialDetail?.logs ?? []);
  const [activeStage, setActiveStage] = useState<string>(
    initialDetail?.release.build_stage || "queued"
  );
  const [streamStatus, setStreamStatus] = useState<string>(
    initialDetail?.release.status || "building"
  );
  const [streamError, setStreamError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(!initialDetail);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [isStreamLive, setIsStreamLive] = useState(false);

  const [copiedUrl, setCopiedUrl] = useState(false);
  const [copiedLogs, setCopiedLogs] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const logsEndRef = useRef<HTMLDivElement | null>(null);

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [showSecretsModal, setShowSecretsModal] = useState(false);
  const [showOverridesPanel, setShowOverridesPanel] = useState(false);

  const [overrideBranch, setOverrideBranch] = useState(
    initialDetail?.release.branch || initialDetail?.deployment.branch || initialProject?.default_branch || "main"
  );
  const [overrideRuntime, setOverrideRuntime] = useState<ManualRuntime>(
    initialDetail?.deployment.runtime ?? initialProject?.runtime ?? "node20"
  );
  const [overrideSourceMode, setOverrideSourceMode] = useState<SourceMode>(
    initialDetail?.deployment.source_mode ?? initialProject?.source_mode ?? "git"
  );
  const [overrideRootDir, setOverrideRootDir] = useState(
    initialDetail?.deployment.root_dir || "."
  );
  const [overrideInstallCmd, setOverrideInstallCmd] = useState(
    initialDetail?.deployment.install_cmd || ""
  );
  const [overrideBuildCmd, setOverrideBuildCmd] = useState(
    initialDetail?.deployment.build_cmd || ""
  );
  const [overrideStartCmd, setOverrideStartCmd] = useState(
    initialDetail?.deployment.start_cmd || ""
  );
  const [overrideOutputDir, setOverrideOutputDir] = useState(
    initialDetail?.deployment.output_dir || ""
  );
  const [overrideDockerfilePath, setOverrideDockerfilePath] = useState(
    initialDetail?.deployment.dockerfile_path || initialProject?.dockerfile_path || "Dockerfile"
  );
  const [overrideAppPort, setOverrideAppPort] = useState<number>(
    initialDetail?.deployment.app_port || initialProject?.app_port || 3000
  );
  const [overrideHealthcheckPath, setOverrideHealthcheckPath] = useState(
    initialDetail?.deployment.healthcheck_path || initialProject?.healthcheck_path || "/"
  );
  const [overrideReleaseCmd, setOverrideReleaseCmd] = useState(
    initialDetail?.deployment.release_command || ""
  );

  const syncOverrideStateFromDeployment = useCallback(
    (res: DeploymentDetailResponse) => {
      setOverrideBranch(res.release.branch || res.deployment.branch || "main");
      setOverrideRuntime(res.deployment.runtime ?? "node20");
      setOverrideSourceMode(res.deployment.source_mode ?? "git");
      setOverrideRootDir(res.deployment.root_dir || ".");
      setOverrideInstallCmd(res.deployment.install_cmd || "");
      setOverrideBuildCmd(res.deployment.build_cmd || "");
      setOverrideStartCmd(res.deployment.start_cmd || "");
      setOverrideOutputDir(res.deployment.output_dir || "");
      setOverrideDockerfilePath(res.deployment.dockerfile_path || "Dockerfile");
      setOverrideAppPort(res.deployment.app_port || 3000);
      setOverrideHealthcheckPath(res.deployment.healthcheck_path || "/");
      setOverrideReleaseCmd(res.deployment.release_command || "");
    },
    []
  );

  const refreshDetail = useCallback(async () => {
    try {
      const res = await getDeploymentDetail(projectId, deployId);
      setDetail(res);
      setLogs((prev) => (res.logs.length >= prev.length ? res.logs : prev));
      setActiveStage(res.release.build_stage || "queued");
      setStreamStatus(res.release.status);
      syncOverrideStateFromDeployment(res);
      setLoadError(null);
      return res;
    } catch (err) {
      setLoadError(
        err instanceof Error ? err.message : "Failed to load deployment details."
      );
      return null;
    } finally {
      setIsLoading(false);
    }
  }, [deployId, projectId, syncOverrideStateFromDeployment]);

  useEffect(() => {
    let active = true;
    if (!initialProject && typeof getProject === "function") {
      void Promise.resolve()
        .then(() => getProject(projectId))
        .then((p) => {
          if (active && p) setProject(p);
        })
        .catch(() => {});
    }
    if (initialDetail) {
      return () => {
        active = false;
      };
    }
    void getDeploymentDetail(projectId, deployId)
      .then((res) => {
        if (!active) return;
        setDetail(res);
        setLogs((prev) => (res.logs.length >= prev.length ? res.logs : prev));
        setActiveStage(res.release.build_stage || "queued");
        setStreamStatus(res.release.status);
        syncOverrideStateFromDeployment(res);
        setLoadError(null);
      })
      .catch((err) => {
        if (!active) return;
        setLoadError(
          err instanceof Error
            ? err.message
            : "Failed to load deployment details."
        );
      })
      .finally(() => {
        if (active) setIsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [deployId, initialDetail, initialProject, projectId, syncOverrideStateFromDeployment]);

  const isTerminal =
    streamStatus === "live" ||
    streamStatus === "failed" ||
    streamStatus === "superseded" ||
    streamStatus === "stopped";

  useEffect(() => {
    if (!detail || isTerminal || initialDetail) return;
    const unsubscribe = subscribeDeploymentStream(projectId, detail.release.id, {
      onEvent: (ev) => {
        setIsStreamLive(!ev.done);
        if (ev.stage) setActiveStage(ev.stage);
        if (ev.status) setStreamStatus(ev.status);
        if (ev.error) setStreamError(ev.error);
        if (ev.type === "snapshot" && Array.isArray(ev.logs)) {
          setLogs(ev.logs);
        } else if (ev.line) {
          setLogs((prev) => [...prev.slice(-499), ev.line as string]);
        }
        if (ev.done) {
          setIsStreamLive(false);
          void refreshDetail();
        }
      },
      onError: () => {
        setIsStreamLive(false);
      },
    });
    return () => {
      unsubscribe();
    };
  }, [detail, initialDetail, isTerminal, projectId, refreshDetail]);

  // Safety fallback poll while build is still in-flight if SSE disconnects
  useEffect(() => {
    if (isTerminal || isStreamLive || initialDetail) return;
    const timer = setInterval(() => {
      void refreshDetail();
    }, 3000);
    return () => clearInterval(timer);
  }, [initialDetail, isStreamLive, isTerminal, refreshDetail]);

  useEffect(() => {
    if (!autoScroll) return;
    if (typeof logsEndRef.current?.scrollIntoView === "function") {
      logsEndRef.current.scrollIntoView({ behavior: "auto" });
    }
  }, [autoScroll, logs.length]);

  const release = detail?.release;
  const deployment = detail?.deployment;
  const effectiveStatus = streamStatus || release?.status || "building";
  const effectiveError = streamError || release?.error || deployment?.last_error;

  const currentStageIdx = useMemo(() => {
    if (effectiveStatus === "live") return STAGE_STEPS.length - 1;
    return stageIndex(activeStage);
  }, [activeStage, effectiveStatus]);

  async function handleCopyUrl() {
    if (!deployment?.url) return;
    await copyTextToClipboard(deployment.url);
    setCopiedUrl(true);
    setTimeout(() => setCopiedUrl(false), 1800);
  }

  async function handleCopyAllLogs() {
    await copyTextToClipboard(logs.join("\n"));
    setCopiedLogs(true);
    setTimeout(() => setCopiedLogs(false), 1800);
  }

  async function openInIDE(file: string | undefined, line: number | undefined) {
    if (!file || !project) return;
    setBusyAction("ide");
    try {
      // Wake project if needed
      const target = project.active_session_id
        ? project
        : await wakeProject(project.id);
      if (target.active_session_id) {
        // Navigate to session with file and line query params
        const fileEncoded = encodeURIComponent(file);
        const lineParam = line ? `&line=${line}` : "";
        router.push(
          `/session/${target.active_session_id}?project=${encodeURIComponent(target.id)}&file=${fileEncoded}${lineParam}`
        );
      }
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to open project IDE."
      );
    } finally {
      setBusyAction(null);
    }
  }

  const manualOverrideDraft: ManualDeployConfigDraft = useMemo(
    () =>
      createEmptyManualDraft({
        runtime: overrideRuntime,
        branch: overrideBranch || "main",
        source_mode: overrideSourceMode,
        root_directory: overrideRootDir || ".",
        install_command: overrideInstallCmd,
        build_command: overrideBuildCmd,
        start_command: overrideStartCmd,
        output_directory: overrideOutputDir || (overrideRuntime === "static" ? "dist" : ""),
        dockerfile_path: overrideDockerfilePath || "Dockerfile",
        app_port: overrideAppPort || 3000,
        healthcheck_path: overrideHealthcheckPath || "/",
      }),
    [
      overrideRuntime,
      overrideBranch,
      overrideSourceMode,
      overrideRootDir,
      overrideInstallCmd,
      overrideBuildCmd,
      overrideStartCmd,
      overrideOutputDir,
      overrideDockerfilePath,
      overrideAppPort,
      overrideHealthcheckPath,
    ]
  );

  const overrideValidationError = useMemo(
    () => validateManualDeployDraft(manualOverrideDraft),
    [manualOverrideDraft]
  );

  function handleOverrideDraftChange(next: ManualDeployConfigDraft) {
    setOverrideRuntime(next.runtime);
    setOverrideSourceMode(next.source_mode);
    setOverrideRootDir(next.root_directory);
    setOverrideInstallCmd(next.install_command);
    setOverrideBuildCmd(next.build_command);
    setOverrideStartCmd(next.start_command);
    setOverrideOutputDir(next.output_directory);
    setOverrideDockerfilePath(next.dockerfile_path || "Dockerfile");
    const portNum = Number(next.app_port);
    if (Number.isInteger(portNum) && portNum >= 1 && portNum <= 65535) {
      setOverrideAppPort(portNum);
    }
    setOverrideHealthcheckPath(next.healthcheck_path || "/");
  }

  async function handleSaveProjectConfigOnly() {
    if (overrideValidationError) {
      setActionError(overrideValidationError);
      return;
    }
    setBusyAction("save_settings");
    setActionError(null);
    try {
      const cfg = manualDraftToConfig(manualOverrideDraft);
      const updated = await updateProject(projectId, {
        default_branch: overrideBranch.trim() || "main",
        deploy_mode: "manual",
        auto_deploy_on_push: false,
        source_mode: overrideSourceMode,
        runtime: overrideRuntime,
        root_directory: overrideRootDir.trim() || ".",
        install_command: overrideInstallCmd.trim() || "",
        build_command: overrideBuildCmd.trim() || "",
        start_command: overrideStartCmd.trim() || "",
        output_directory: overrideOutputDir.trim() || "",
        dockerfile_path: overrideDockerfilePath.trim() || "Dockerfile",
        app_port: overrideAppPort,
        healthcheck_path: overrideHealthcheckPath.trim() || "/",
        manual_config: cfg,
      });
      setProject(updated);
      await refreshDetail();
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to save project settings."
      );
    } finally {
      setBusyAction(null);
    }
  }

  async function handleRetryDeploy(withOverrides = false) {
    if (withOverrides && overrideValidationError) {
      setActionError(overrideValidationError);
      return;
    }
    setBusyAction("retry");
    setActionError(null);
    try {
      const cfg = manualDraftToConfig(manualOverrideDraft);
      const res = await triggerProjectDeploy(projectId, {
        async_mode: true,
        branch: overrideBranch.trim() || release?.branch || deployment?.branch || undefined,
        ...(withOverrides
          ? {
              deploy_mode: "manual",
              auto_deploy: false,
              auto_deploy_on_push: false,
              source_mode: overrideSourceMode,
              runtime: overrideRuntime,
              root_dir: overrideRootDir.trim() || ".",
              root_directory: overrideRootDir.trim() || ".",
              install_cmd: overrideInstallCmd.trim(),
              install_command: overrideInstallCmd.trim() || null,
              build_cmd: overrideBuildCmd.trim(),
              build_command: overrideBuildCmd.trim() || null,
              start_cmd: overrideStartCmd.trim(),
              start_command: overrideStartCmd.trim() || null,
              output_dir: overrideOutputDir.trim(),
              output_directory: overrideOutputDir.trim() || null,
              dockerfile_path:
                overrideRuntime === "dockerfile"
                  ? overrideDockerfilePath.trim() || "Dockerfile"
                  : undefined,
              app_port: overrideAppPort,
              healthcheck_path: overrideHealthcheckPath.trim() || "/",
              release_command: overrideReleaseCmd.trim(),
              manual_config: cfg,
            }
          : {}),
      });
      const nextRelId = res.releases?.[0]?.id || res.id;
      navigate(`/projects/${projectId}/deployments/${nextRelId}`);
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to trigger redeploy."
      );
    } finally {
      setBusyAction(null);
    }
  }

  async function handlePromote(rel: DeploymentReleaseResponse) {
    setBusyAction(`promote-${rel.id}`);
    setActionError(null);
    try {
      await promoteDeployment(rel.id);
      await refreshDetail();
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : `Failed to promote v${rel.version}.`
      );
    } finally {
      setBusyAction(null);
    }
  }

  async function handleOpenIde() {
    if (!project) return;
    setBusyAction("ide");
    try {
      const target = project.active_session_id
        ? project
        : await wakeProject(project.id);
      if (target.active_session_id) {
        navigate(
          `/session/${target.active_session_id}?project=${encodeURIComponent(target.id)}`
        );
      }
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to open project IDE."
      );
    } finally {
      setBusyAction(null);
    }
  }

  return (
    <div className="min-h-screen bg-[#FFFFFF] text-[#111827]">
      <header className="sticky top-0 z-30 h-12 border-b border-[#E5E7EB] bg-[#FFFFFF]">
        <div className="mx-auto flex h-full max-w-5xl items-center justify-between px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-2.5">
            <Link
              href="/"
              className="inline-flex shrink-0 items-center rounded px-1 py-1 hover:bg-[#F1F5F9]"
            >
              <BrandLogo />
            </Link>
            <span className="text-[#CBD5E1]">/</span>
            <Link
              href="/dashboard"
              className="text-xs font-medium text-[#64748B] hover:text-[#111827]"
            >
              Projects
            </Link>
            {project && (
              <>
                <span className="text-[#CBD5E1]">/</span>
                <Link
                  href={`/projects/${project.id}`}
                  className="truncate text-xs font-medium text-[#64748B] hover:text-[#111827]"
                >
                  {project.name}
                </Link>
              </>
            )}
            {release && (
              <>
                <span className="text-[#CBD5E1]">/</span>
                <span className="font-mono text-xs font-semibold text-[#111827]">
                  v{release.version}
                </span>
              </>
            )}
          </div>

          <div className="flex items-center gap-2">
            {project && (
              <button
                type="button"
                disabled={busyAction === "ide"}
                onClick={() => void handleOpenIde()}
                className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-50"
              >
                <Code2 className="h-3.5 w-3.5 text-[#64748B]" />
                <span>Open IDE</span>
              </button>
            )}
            <AccountMenu
              user={user}
              authConfig={authConfig}
              onLogout={onLogout}
              compact
            />
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-5xl px-4 py-6 sm:px-6 space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Link
            href="/dashboard"
            className="inline-flex items-center gap-1 text-xs font-medium text-[#64748B] hover:text-[#111827]"
          >
            <ArrowLeft className="h-3 w-3" />
            <span>Back to Dashboard</span>
          </Link>
          <button
            type="button"
            onClick={() => void refreshDetail()}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#64748B] hover:text-[#111827]"
          >
            <RefreshCw className="h-3 w-3" />
            <span>Refresh</span>
          </button>
        </div>

        {isLoading ? (
          <div className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] px-4 py-10 text-center text-xs text-[#64748B]">
            Loading deployment status and logs...
          </div>
        ) : loadError ? (
          <div className="rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-4 py-3 text-xs text-[#DC2626]">
            {loadError}
          </div>
        ) : detail && deployment && release ? (
          <>
            {/* Top Status & Domain Banner */}
            <section className="rounded-lg border border-[#E5E7EB] bg-white p-5">
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <h1 className="text-lg font-semibold text-[#111827]">
                      Deployment v{release.version}
                    </h1>
                    <StatusBadge status={effectiveStatus} />
                    {deployment.service_type === "static" && (
                      <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                        Static Site
                      </span>
                    )}
                    {deployment.service_type === "worker" && (
                      <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[10px] font-medium text-[#111827]">
                        Background Worker
                      </span>
                    )}
                    <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 font-mono text-[10px] text-[#64748B]">
                      {release.trigger_type || "manual"}
                    </span>
                    <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                      Manual · {deployment.runtime ?? overrideRuntime ?? "node20"}
                    </span>
                  </div>

                  {(project?.latest_remote_sha || project?.latest_commit_sha) &&
                    (project.latest_remote_sha || project.latest_commit_sha) !==
                      release.commit_sha && (
                      <div className="flex flex-wrap items-center gap-2 rounded-md border border-[#A5F3FC] bg-[#ECFEFF] px-3 py-1.5 text-xs text-[#0E7490]">
                        <span className="font-semibold">New commit on GitHub:</span>
                        <span className="font-mono">
                          @{(project.latest_remote_sha || project.latest_commit_sha || "").slice(0, 7)}
                        </span>
                        {(project.latest_remote_commit_msg || project.latest_commit_message) && (
                          <span className="truncate max-w-sm text-[#111827]">
                            {project.latest_remote_commit_msg || project.latest_commit_message}
                          </span>
                        )}
                      </div>
                    )}

                  {deployment.url ? (
                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      <a
                        href={deployment.url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 font-mono font-medium text-[#0891B2] hover:underline"
                      >
                        <span>{deployment.url}</span>
                        <ExternalLink className="h-3 w-3" />
                      </a>
                      <button
                        type="button"
                        onClick={() => void handleCopyUrl()}
                        aria-label="Copy deployment URL"
                        className="inline-flex h-6 items-center gap-1 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-2 text-[11px] text-[#64748B] hover:text-[#111827]"
                      >
                        {copiedUrl ? (
                          <>
                            <Check className="h-3 w-3 text-[#16A34A]" />
                            <span>Copied</span>
                          </>
                        ) : (
                          <>
                            <ClipboardCopy className="h-3 w-3" />
                            <span>Copy</span>
                          </>
                        )}
                      </button>
                    </div>
                  ) : deployment.service_type === "worker" ? (
                    <p className="font-mono text-[11px] text-[#64748B]">
                      Private background worker · Always-On (no public HTTP route)
                    </p>
                  ) : null}

                  <div className="flex flex-wrap items-center gap-3 text-[11px] text-[#64748B]">
                    {(release.branch || deployment.branch) && (
                      <span className="inline-flex items-center gap-1 font-mono">
                        <GitBranch className="h-3 w-3" />
                        {release.branch || deployment.branch}
                      </span>
                    )}
                    {release.commit_sha && (
                      <span className="font-mono">@{release.commit_sha}</span>
                    )}
                    {release.commit_message && (
                      <span className="max-w-md truncate text-[#111827]">
                        {release.commit_message}
                      </span>
                    )}
                    {deployment.root_dir && deployment.root_dir !== "." && (
                      <span className="font-mono">root: {deployment.root_dir}</span>
                    )}
                    {release.build_duration_ms != null && (
                      <span className="font-mono">
                        build {(release.build_duration_ms / 1000).toFixed(1)}s
                      </span>
                    )}
                    {deployment.managed_pg_enabled && (
                      <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                        Managed Postgres
                      </span>
                    )}
                    {deployment.managed_redis_enabled && (
                      <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                        Managed Redis
                      </span>
                    )}
                    {deployment.release_command && (
                      <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 font-mono text-[10px] text-[#64748B]">
                        migrate: {deployment.release_command}
                      </span>
                    )}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex h-8 items-center rounded-md border border-[#E5E7EB] bg-[#F8FAFC] px-2.5 font-mono text-[11px] text-[#64748B]">
                    Manual Trigger Only
                  </span>

                  {effectiveStatus === "live" && deployment.url && (
                    <a
                      href={deployment.url}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937]"
                    >
                      <span>Visit Site</span>
                      <ExternalLink className="h-3.5 w-3.5" />
                    </a>
                  )}

                  <input
                    type="text"
                    value={overrideBranch}
                    onChange={(e) => setOverrideBranch(e.target.value)}
                    aria-label="Target branch for deploy"
                    placeholder="main"
                    className="h-8 w-28 rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#111827]"
                  />

                  <button
                    type="button"
                    onClick={() => setShowOverridesPanel((prev) => !prev)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
                  >
                    <Settings2 className="h-3.5 w-3.5 text-[#64748B]" />
                    <span>Settings</span>
                  </button>

                  <button
                    type="button"
                    disabled={busyAction === "retry"}
                    onClick={() => void handleRetryDeploy(false)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-50"
                  >
                    {busyAction === "retry" ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Rocket className="h-3.5 w-3.5 text-[#0891B2]" />
                    )}
                    <span>Deploy Now</span>
                  </button>
                </div>
              </div>

                {showOverridesPanel && effectiveStatus !== "failed" && (
                  <div className="mt-4 border-t border-[#E5E7EB] pt-4 space-y-3">
                    <ManualDeployConfigForm
                      title="Manual Build & Runtime Configuration"
                      value={manualOverrideDraft}
                      onChange={handleOverrideDraftChange}
                      showBranch={false}
                      showSourceMode={true}
                      showEnvVars={false}
                      compact={true}
                      validationError={overrideValidationError}
                    />

                    <div>
                      <label className="block text-[11px] font-medium text-[#64748B]">
                        Release Command (Migrate)
                      </label>
                      <input
                        type="text"
                        value={overrideReleaseCmd}
                        onChange={(e) => setOverrideReleaseCmd(e.target.value)}
                        placeholder="Optional migration command"
                        className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs"
                      />
                    </div>

                    <div className="flex flex-wrap justify-end gap-2">
                      <button
                        type="button"
                        disabled={busyAction !== null || Boolean(overrideValidationError)}
                        onClick={() => void handleSaveProjectConfigOnly()}
                        className="h-8 rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-50"
                      >
                        {busyAction === "save_settings" ? "Saving..." : "Save Settings"}
                      </button>
                      <button
                        type="button"
                        disabled={busyAction !== null || Boolean(overrideValidationError)}
                        onClick={() => void handleRetryDeploy(true)}
                        className="h-8 rounded-md bg-[#0891B2] px-3 text-xs font-medium text-white hover:bg-[#0E7490] disabled:opacity-50"
                      >
                        Save &amp; Redeploy
                      </button>
                    </div>
                  </div>
                )}

              {/* Structured Build Stage Stepper */}
              <div className="mt-5 grid grid-cols-2 gap-2 border-t border-[#E5E7EB] pt-4 sm:grid-cols-4 lg:grid-cols-8">
                {STAGE_STEPS.map((step, idx) => {
                  const isFailedStep =
                    effectiveStatus === "failed" && idx === currentStageIdx;
                  const isDoneStep =
                    effectiveStatus === "live" ||
                    (idx < currentStageIdx && effectiveStatus !== "failed");
                  const isCurrentStep =
                    !isDoneStep && !isFailedStep && idx === currentStageIdx;

                  return (
                    <div
                      key={step.id}
                      className={`flex items-center gap-2 rounded-md border px-2.5 py-2 text-xs ${
                        isFailedStep
                          ? "border-[#FECACA] bg-[#FEF2F2] text-[#DC2626]"
                          : isDoneStep
                          ? "border-[#BBF7D0] bg-[#F0FDF4] text-[#15803D]"
                          : isCurrentStep
                          ? "border-[#A5F3FC] bg-[#ECFEFF] text-[#0E7490]"
                          : "border-[#E5E7EB] bg-[#F8FAFC] text-[#64748B]"
                      }`}
                    >
                      {isFailedStep ? (
                        <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                      ) : isDoneStep ? (
                        <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                      ) : isCurrentStep ? (
                        <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                      ) : (
                        <span className="h-2 w-2 rounded-full bg-[#CBD5E1]" />
                      )}
                      <span className="truncate font-medium">{step.label}</span>
                    </div>
                  );
                })}
              </div>

              {release.services && release.services.length > 1 && (
                <div className="mt-4 border-t border-[#E5E7EB] pt-3">
                  <div className="mb-2 text-[11px] font-semibold uppercase tracking-wide text-[#64748B]">
                    Services ({release.services.length})
                  </div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                    {release.services.map((svc) => (
                      <div
                        key={svc.name}
                        className="flex items-center justify-between gap-2 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] px-3 py-2 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5 font-mono font-semibold text-[#111827]">
                            <span>{svc.name}</span>
                            {svc.route_prefix && (
                              <span className="rounded bg-white px-1 py-0.5 text-[10px] font-normal text-[#0891B2] border border-[#E5E7EB]">
                                {svc.route_prefix}
                              </span>
                            )}
                          </div>
                          <div className="truncate font-mono text-[10px] text-[#64748B]">
                            {svc.service_type} · {svc.root_dir}
                            {svc.port ? ` :${svc.port}` : ""}
                          </div>
                        </div>
                        {svc.reused_cached && (
                          <span className="shrink-0 rounded border border-[#BBF7D0] bg-[#F0FDF4] px-1.5 py-0.5 text-[10px] font-medium text-[#15803D]">
                            Cached
                          </span>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </section>

            {actionError && (
              <div className="rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
                {actionError}
              </div>
            )}

            {/* Failure Diagnostics & One-Click Recovery Bar */}
            {effectiveStatus === "failed" && (
              <section
                aria-label="Failure recovery options"
                className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] p-4 space-y-3"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2 text-xs font-semibold text-[#DC2626]">
                      <AlertTriangle className="h-4 w-4" />
                      <span>
                        {release.diagnostic?.title || "Build failed"}
                      </span>
                    </div>
                    <p className="mt-1 text-xs text-[#7F1D1D]">
                      {release.diagnostic?.cause || effectiveError || "Build did not complete successfully."}
                    </p>
                    {release.diagnostic?.suggested_action && (
                      <p className="mt-1 text-[11px] text-[#991B1B]">
                        {release.diagnostic.fix || release.diagnostic.suggested_action}
                      </p>
                    )}
                    {release.diagnostic?.file && release.diagnostic.line !== undefined && release.diagnostic.file !== null && (
                      <p className="mt-2 font-mono text-xs text-neutral-700">
                        {release.diagnostic.file}{release.diagnostic.line ? `:${release.diagnostic.line}` : ""}
                      </p>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void handleRetryDeploy(false)}
                      disabled={busyAction === "retry"}
                      className="inline-flex h-7 items-center gap-1 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937]"
                    >
                      <RefreshCw className="h-3 w-3" />
                      <span>Retry</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => setShowSecretsModal(true)}
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
                    >
                      <KeyRound className="h-3 w-3 text-[#64748B]" />
                      <span>Edit Env Vars</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => setShowOverridesPanel((prev) => !prev)}
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
                    >
                      <Settings2 className="h-3 w-3 text-[#64748B]" />
                      <span>Edit Build Overrides</span>
                    </button>
                    {release.diagnostic?.file && release.diagnostic?.line !== undefined && (
                      <button
                        type="button"
                        onClick={() => void openInIDE(
                          release.diagnostic?.file ?? undefined,
                          release.diagnostic?.line ?? undefined
                        )}
                        disabled={busyAction === "ide"}
                        className="inline-flex h-7 items-center gap-1 rounded-md border border-[#0891B2] bg-[#ECFEFF] px-2.5 text-xs font-medium text-[#0E7490] hover:bg-[#CFFAFE] disabled:opacity-50"
                      >
                        <Code2 className="h-3 w-3" />
                        <span>Fix in IDE</span>
                      </button>
                    )}
                  </div>
                </div>

                {showOverridesPanel && (
                  <div className="mt-3 rounded-md border border-[#E5E7EB] bg-white p-4 space-y-3">
                    <ManualDeployConfigForm
                      title="Edit Manual Build & Runtime Overrides"
                      value={manualOverrideDraft}
                      onChange={handleOverrideDraftChange}
                      showBranch={false}
                      showSourceMode={true}
                      showEnvVars={false}
                      compact={true}
                      validationError={overrideValidationError}
                    />
                    <div className="flex flex-wrap items-end gap-3">
                      <div className="flex-1 min-w-[200px]">
                        <label className="block text-[11px] font-medium text-[#64748B]">
                          Release Command (Migrate)
                        </label>
                        <input
                          type="text"
                          value={overrideReleaseCmd}
                          onChange={(e) => setOverrideReleaseCmd(e.target.value)}
                          className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] px-2.5 font-mono text-xs"
                        />
                      </div>
                      <button
                        type="button"
                        disabled={busyAction === "retry" || Boolean(overrideValidationError)}
                        onClick={() => void handleRetryDeploy(true)}
                        className="h-8 rounded-md bg-[#0891B2] px-3 text-xs font-medium text-white hover:bg-[#0E7490] disabled:opacity-50"
                      >
                        Save &amp; Redeploy
                      </button>
                    </div>
                  </div>
                )}
              </section>
            )}

            {/* Live Build Logs Console */}
            <section
              aria-label="Build logs console"
              className="overflow-hidden rounded-lg border border-[#E5E7EB] bg-white"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E5E7EB] bg-[#F8FAFC] px-4 py-2.5">
                <div className="flex items-center gap-2">
                  <h2 className="text-xs font-semibold text-[#111827]">
                    Build &amp; Cutover Logs
                  </h2>
                  {isStreamLive && (
                    <span className="inline-flex items-center gap-1 rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                      <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#0891B2]" />
                      Streaming
                    </span>
                  )}
                  <span className="font-mono text-[11px] text-[#64748B]">
                    {logs.length} lines
                  </span>
                </div>

                <div className="flex items-center gap-2">
                  <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-[#64748B]">
                    <input
                      type="checkbox"
                      checked={autoScroll}
                      onChange={(e) => setAutoScroll(e.target.checked)}
                      className="h-3 w-3 rounded border-[#CBD5E1]"
                    />
                    <span>Auto-scroll</span>
                  </label>
                  <button
                    type="button"
                    onClick={() => void handleCopyAllLogs()}
                    disabled={logs.length === 0}
                    className="inline-flex h-6 items-center gap-1 rounded border border-[#E5E7EB] bg-white px-2 text-[11px] font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-40"
                  >
                    {copiedLogs ? (
                      <>
                        <Check className="h-3 w-3 text-[#16A34A]" />
                        <span>Copied</span>
                      </>
                    ) : (
                      <>
                        <ClipboardCopy className="h-3 w-3 text-[#64748B]" />
                        <span>Copy Logs</span>
                      </>
                    )}
                  </button>
                </div>
              </div>

              <div className="max-h-[420px] overflow-y-auto bg-[#F8FAFC] p-4 font-mono text-[11px] leading-5 text-[#111827]">
                {logs.length === 0 ? (
                  <p className="text-[#64748B]">Waiting for build output...</p>
                ) : (
                  logs.map((line, idx) => {
                    const isErr = /error|failed|fatal|ts\d+:/i.test(line);
                    const isInfo = line.startsWith("[branchbox]") || line.startsWith("[auto-heal]");
                    return (
                      <div
                        key={`${idx}-${line.slice(0, 16)}`}
                        className={`whitespace-pre-wrap break-all ${
                          isErr
                            ? "text-[#DC2626]"
                            : isInfo
                            ? "text-[#0E7490] font-medium"
                            : "text-[#1E293B]"
                        }`}
                      >
                        {line}
                      </div>
                    );
                  })
                )}
                <div ref={logsEndRef} />
              </div>
            </section>

            {/* Release History & Instant Rollback / Promote */}
            <section className="overflow-hidden rounded-lg border border-[#E5E7EB] bg-white">
              <div className="border-b border-[#E5E7EB] bg-[#F8FAFC] px-4 py-2.5">
                <h2 className="text-xs font-semibold text-[#111827]">
                  Release History ({deployment.releases.length})
                </h2>
              </div>
              <div className="divide-y divide-[#E5E7EB]">
                {deployment.releases.map((rel) => {
                  const isCurrentViewed = rel.id === release.id;
                  const canPromote =
                    rel.id !== deployment.active_release_id &&
                    (rel.status === "superseded" || rel.status === "stopped");
                  return (
                    <div
                      key={rel.id}
                      className={`flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 ${
                        isCurrentViewed ? "bg-[#F8FAFC]" : "hover:bg-[#F8FAFC]/60"
                      }`}
                    >
                      <div className="min-w-0 flex flex-wrap items-center gap-2.5">
                        <Link
                          href={`/projects/${projectId}/deployments/${rel.id}`}
                          className="font-mono text-xs font-semibold text-[#111827] hover:text-[#0891B2]"
                        >
                          v{rel.version}
                        </Link>
                        <StatusBadge status={rel.status} />
                        {rel.commit_sha && (
                          <span className="font-mono text-[11px] text-[#64748B]">
                            @{rel.commit_sha}
                          </span>
                        )}
                        {rel.branch && (
                          <span className="font-mono text-[11px] text-[#64748B]">
                            {rel.branch}
                          </span>
                        )}
                        {rel.commit_message && (
                          <span className="max-w-xs truncate text-xs text-[#64748B]">
                            {rel.commit_message}
                          </span>
                        )}
                      </div>

                      <div className="flex items-center gap-2">
                        {canPromote && (
                          <button
                            type="button"
                            disabled={busyAction === `promote-${rel.id}`}
                            onClick={() => void handlePromote(rel)}
                            className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
                          >
                            <RotateCcw className="h-3 w-3" />
                            <span>
                              {busyAction === `promote-${rel.id}`
                                ? "Promoting..."
                                : "Promote"}
                            </span>
                          </button>
                        )}
                        {!isCurrentViewed && (
                          <Link
                            href={`/projects/${projectId}/deployments/${rel.id}`}
                            className="inline-flex h-7 items-center rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#64748B] hover:text-[#111827]"
                          >
                            Logs
                          </Link>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>

              {release.services && release.services.length > 1 && (
                <div className="mt-4 border-t border-[#E5E7EB] pt-3">
                  <div className="mb-2 text-[11px] font-semibold uppercase tracking-wide text-[#64748B]">
                    Services ({release.services.length})
                  </div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                    {release.services.map((svc) => (
                      <div
                        key={svc.name}
                        className="flex items-center justify-between gap-2 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] px-3 py-2 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5 font-mono font-semibold text-[#111827]">
                            <span>{svc.name}</span>
                            {svc.route_prefix && (
                              <span className="rounded bg-white px-1 py-0.5 text-[10px] font-normal text-[#0891B2] border border-[#E5E7EB]">
                                {svc.route_prefix}
                              </span>
                            )}
                          </div>
                          <div className="truncate font-mono text-[10px] text-[#64748B]">
                            {svc.service_type} · {svc.root_dir}
                            {svc.port ? ` :${svc.port}` : ""}
                          </div>
                        </div>
                        {svc.reused_cached && (
                          <span className="shrink-0 rounded border border-[#BBF7D0] bg-[#F0FDF4] px-1.5 py-0.5 text-[10px] font-medium text-[#15803D]">
                            Cached
                          </span>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </section>
          </>
        ) : null}
      </main>

      {showSecretsModal && project && (
        <ProjectSecretsModal
          projectId={project.id}
          projectName={project.name}
          workspaceStatus={project.workspace_status}
          isOpen={true}
          onClose={() => setShowSecretsModal(false)}
        />
      )}
    </div>
  );
}
