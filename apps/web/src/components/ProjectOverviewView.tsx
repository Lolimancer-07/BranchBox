"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  Check,
  CheckCircle2,
  ClipboardCopy,
  Code2,
  ExternalLink,
  GitBranch,
  History,
  KeyRound,
  Loader2,
  RefreshCw,
  Rocket,
  RotateCcw,
} from "lucide-react";

import AccountMenu from "./AccountMenu";
import { BrandLogo } from "./BrandLogo";
import ManualDeployConfigForm from "./ManualDeployConfigForm";
import ProjectSecretsModal from "./ProjectSecretsModal";
import {
  createEmptyManualDraft,
  manualDraftToConfig,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
} from "./ManualDeployPresets";
import { copyTextToClipboard } from "../lib/clipboard";
import {
  getProject,
  getProjectDeployment,
  promoteDeployment,
  triggerProjectDeploy,
  updateProject,
  updateProjectDeploymentSettings,
  wakeProject,
} from "../lib/projects-client";
import type {
  AuthConfigResponse,
  AuthUserResponse,
  DeploymentReleaseResponse,
  DeploymentResponse,
  HostingMode,
  ProjectResponse,
} from "./types";

interface ProjectOverviewViewProps {
  user: AuthUserResponse;
  authConfig?: AuthConfigResponse | null;
  onLogout: () => Promise<void> | void;
  projectId: string;
  initialProject?: ProjectResponse | null;
  initialDeployment?: DeploymentResponse | null;
  initialDeployBaseDomain?: string;
  onNavigate?: (path: string) => void;
}

function projectToManualDraft(
  project?: ProjectResponse | null,
  deployment?: DeploymentResponse | null
): ManualDeployConfigDraft {
  return createEmptyManualDraft({
    runtime: project?.runtime ?? deployment?.runtime ?? "node20",
    branch: project?.default_branch || deployment?.branch || "main",
    source_mode: project?.source_mode ?? deployment?.source_mode ?? "git",
    hosting_mode:
      project?.hosting_mode ??
      (deployment && deployment.scale_to_zero === false ? "always_on" : "scale_to_zero"),
    idle_sleep_minutes:
      project?.idle_sleep_minutes ??
      (deployment?.idle_timeout_seconds
        ? Math.max(1, Math.round(deployment.idle_timeout_seconds / 60))
        : 15),
    root_directory: project?.root_directory || deployment?.root_dir || ".",
    install_command: project?.install_command ?? deployment?.install_cmd ?? "",
    build_command: project?.build_command ?? deployment?.build_cmd ?? "",
    start_command: project?.start_command ?? deployment?.start_cmd ?? "",
    output_directory: project?.output_directory ?? deployment?.output_dir ?? "",
    dockerfile_path: project?.dockerfile_path ?? deployment?.dockerfile_path ?? "Dockerfile",
    app_port: project?.app_port ?? deployment?.app_port ?? 3000,
    healthcheck_path: project?.healthcheck_path ?? deployment?.healthcheck_path ?? "/",
  });
}

export default function ProjectOverviewView({
  user,
  authConfig,
  onLogout,
  projectId,
  initialProject = null,
  initialDeployment = null,
  initialDeployBaseDomain = "",
  onNavigate,
}: ProjectOverviewViewProps) {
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

  const [project, setProject] = useState<ProjectResponse | null>(initialProject);
  const [deployment, setDeployment] = useState<DeploymentResponse | null>(initialDeployment);
  const [deployBaseDomain, setDeployBaseDomain] = useState<string>(initialDeployBaseDomain);
  const [draft, setDraft] = useState<ManualDeployConfigDraft>(() =>
    projectToManualDraft(initialProject, initialDeployment)
  );
  const [subdomain, setSubdomain] = useState<string>(initialDeployment?.subdomain || "");
  const [hostingMode, setHostingMode] = useState<HostingMode>(
    initialProject?.hosting_mode ??
      (initialDeployment && initialDeployment.scale_to_zero === false
        ? "always_on"
        : "scale_to_zero")
  );
  const [idleSleepMinutes, setIdleSleepMinutes] = useState<number>(
    initialProject?.idle_sleep_minutes ??
      (initialDeployment?.idle_timeout_seconds
        ? Math.max(1, Math.round(initialDeployment.idle_timeout_seconds / 60))
        : 15)
  );

  const [isLoading, setIsLoading] = useState(!initialProject);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [copiedUrl, setCopiedUrl] = useState(false);
  const [showSecretsModal, setShowSecretsModal] = useState(false);

  const fetchProjectData = useCallback(async () => {
    const [projRes, depRes] = await Promise.all([
      getProject(projectId),
      getProjectDeployment(projectId),
    ]);
    return { projRes, depRes };
  }, [projectId]);

  const applyProjectData = useCallback(
    ({
      projRes,
      depRes,
    }: {
      projRes: ProjectResponse;
      depRes: { deployment?: DeploymentResponse | null; deploy_base_domain: string };
    }) => {
      setProject(projRes);
      setDeployment(depRes.deployment ?? null);
      setDeployBaseDomain(depRes.deploy_base_domain || "");
      setDraft(projectToManualDraft(projRes, depRes.deployment ?? null));
      if (depRes.deployment?.subdomain) {
        setSubdomain(depRes.deployment.subdomain);
      }
      const nextHosting: HostingMode =
        projRes.hosting_mode ??
        (depRes.deployment && depRes.deployment.scale_to_zero === false
          ? "always_on"
          : "scale_to_zero");
      setHostingMode(nextHosting);
      setIdleSleepMinutes(
        projRes.idle_sleep_minutes ??
          (depRes.deployment?.idle_timeout_seconds
            ? Math.max(1, Math.round(depRes.deployment.idle_timeout_seconds / 60))
            : 15)
      );
      setError(null);
    },
    []
  );

  const loadAll = useCallback(async () => {
    setIsLoading(true);
    try {
      const res = await fetchProjectData();
      applyProjectData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load project.");
    } finally {
      setIsLoading(false);
    }
  }, [applyProjectData, fetchProjectData]);

  useEffect(() => {
    if (initialProject) return;
    let active = true;
    void fetchProjectData()
      .then((res) => {
        if (active) applyProjectData(res);
      })
      .catch((err) => {
        if (active) {
          setError(err instanceof Error ? err.message : "Failed to load project.");
        }
      })
      .finally(() => {
        if (active) setIsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [applyProjectData, fetchProjectData, initialProject]);

  const validationError = useMemo(() => validateManualDeployDraft(draft), [draft]);

  const latestRemoteSha =
    project?.latest_remote_sha || project?.latest_commit_sha || null;
  const latestRemoteMsg =
    project?.latest_remote_commit_msg || project?.latest_commit_message || null;
  const activeRelease = useMemo(() => {
    if (!deployment) return null;
    return (
      deployment.releases.find((r) => r.id === deployment.active_release_id) ||
      deployment.releases[0] ||
      null
    );
  }, [deployment]);
  const hasNewRemoteCommit = Boolean(
    latestRemoteSha && latestRemoteSha !== activeRelease?.commit_sha
  );

  const handleSaveConfig = async () => {
    if (validationError) {
      setError(validationError);
      return;
    }
    setBusyAction("save");
    setError(null);
    setNotice(null);
    try {
      const cfg = manualDraftToConfig({
        ...draft,
        hosting_mode: hostingMode,
        idle_sleep_minutes: String(idleSleepMinutes),
      });
      const updated = await updateProject(projectId, {
        default_branch: cfg.branch,
        deploy_mode: "manual",
        auto_deploy_on_push: false,
        source_mode: cfg.source_mode,
        hosting_mode: cfg.hosting_mode,
        idle_sleep_minutes: cfg.idle_sleep_minutes,
        runtime: cfg.runtime,
        root_directory: cfg.root_directory,
        install_command: cfg.install_command ?? "",
        build_command: cfg.build_command ?? "",
        start_command: cfg.start_command ?? "",
        output_directory: cfg.output_directory ?? "",
        dockerfile_path: cfg.dockerfile_path ?? "Dockerfile",
        app_port: cfg.app_port,
        healthcheck_path: cfg.healthcheck_path,
        manual_config: cfg,
      });
      setProject(updated);
      if (deployment) {
        try {
          const updatedDep = await updateProjectDeploymentSettings(projectId, {
            scale_to_zero: hostingMode === "scale_to_zero",
            idle_timeout_seconds: idleSleepMinutes * 60,
          });
          setDeployment(updatedDep);
        } catch {
          // Non-fatal if deployment row doesn't allow hosting patch yet
        }
      }
      setNotice("Saved manual deployment config.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save config.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleDeployNow = async () => {
    if (validationError) {
      setError(validationError);
      return;
    }
    setBusyAction("deploy");
    setError(null);
    setNotice(null);
    try {
      const cfg = manualDraftToConfig({
        ...draft,
        hosting_mode: hostingMode,
        idle_sleep_minutes: String(idleSleepMinutes),
      });
      const dep = await triggerProjectDeploy(projectId, {
        subdomain: subdomain.trim() || undefined,
        branch: cfg.branch,
        deploy_mode: "manual",
        auto_deploy: false,
        auto_deploy_on_push: false,
        source_mode: cfg.source_mode,
        hosting_mode: cfg.hosting_mode,
        idle_sleep_minutes: cfg.idle_sleep_minutes,
        runtime: cfg.runtime,
        root_dir: cfg.root_directory,
        root_directory: cfg.root_directory,
        install_cmd: cfg.install_command ?? undefined,
        install_command: cfg.install_command ?? null,
        build_cmd: cfg.build_command ?? undefined,
        build_command: cfg.build_command ?? null,
        start_cmd: cfg.start_command ?? undefined,
        start_command: cfg.start_command ?? null,
        output_dir: cfg.output_directory ?? undefined,
        output_directory: cfg.output_directory ?? null,
        dockerfile_path: cfg.dockerfile_path ?? undefined,
        app_port: cfg.app_port,
        healthcheck_path: cfg.healthcheck_path,
        env_vars: cfg.env_vars,
        manual_config: cfg,
        scale_to_zero: hostingMode === "scale_to_zero",
        idle_timeout_seconds: idleSleepMinutes * 60,
        async_mode: true,
      });
      setDeployment(dep);
      const releaseId = dep.releases?.[0]?.id || dep.active_release_id || dep.id;
      navigate(`/projects/${projectId}/deployments/${releaseId}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to trigger deployment.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleOpenIde = async () => {
    if (!project) return;
    setBusyAction("ide");
    setError(null);
    try {
      const target = project.active_session_id ? project : await wakeProject(project.id);
      if (target.active_session_id) {
        navigate(`/session/${target.active_session_id}?project=${encodeURIComponent(target.id)}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to open workspace IDE.");
    } finally {
      setBusyAction(null);
    }
  };

  const handlePromote = async (rel: DeploymentReleaseResponse) => {
    setBusyAction(`promote-${rel.id}`);
    setError(null);
    try {
      const dep = await promoteDeployment(rel.id);
      setDeployment(dep);
      setNotice(`Promoted v${rel.version} to live.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to promote v${rel.version}.`);
    } finally {
      setBusyAction(null);
    }
  };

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
            <span className="text-[#CBD5E1]">/</span>
            <span className="truncate text-xs font-semibold text-[#111827]">
              {project?.name || projectId}
            </span>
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
                <span>{busyAction === "ide" ? "Opening..." : "Open IDE"}</span>
              </button>
            )}
            <AccountMenu user={user} authConfig={authConfig} onLogout={onLogout} compact />
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-5xl space-y-5 px-4 py-6 sm:px-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Link
            href="/dashboard"
            className="inline-flex items-center gap-1 text-xs font-medium text-[#64748B] hover:text-[#111827]"
          >
            <ArrowLeft className="h-3 w-3" />
            <span>Back to Projects</span>
          </Link>
          <button
            type="button"
            onClick={() => void loadAll()}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#64748B] hover:text-[#111827]"
          >
            <RefreshCw className="h-3 w-3" />
            <span>Refresh</span>
          </button>
        </div>

        {isLoading ? (
          <div className="rounded-lg border border-[#E5E7EB] bg-[#F7F8FA] px-4 py-10 text-center text-xs text-[#64748B]">
            Loading project configuration...
          </div>
        ) : !project ? (
          <div className="rounded-md border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-xs text-[#DC2626]">
            {error || "Project not found."}
          </div>
        ) : (
          <>
            {hasNewRemoteCommit && (
              <div
                role="status"
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[#A5F3FC] bg-[#ECFEFF] px-4 py-2.5 text-xs text-[#0E7490]"
              >
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="font-semibold">
                    New commit on GitHub — click Deploy Now
                  </span>
                  <span className="rounded border border-[#A5F3FC] bg-white px-1.5 py-0.5 font-mono text-[11px] text-[#0E7490]">
                    @{(latestRemoteSha || "").slice(0, 7)}
                  </span>
                  {latestRemoteMsg && (
                    <span className="max-w-md truncate text-[#0A0A0A]">
                      {latestRemoteMsg}
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  disabled={busyAction !== null || Boolean(validationError)}
                  onClick={() => void handleDeployNow()}
                  className="inline-flex h-7 items-center gap-1 rounded-md bg-[#0891B2] px-3 text-[11px] font-semibold text-white hover:bg-[#0E7490] disabled:opacity-50"
                >
                  <Rocket className="h-3 w-3" />
                  <span>Deploy Now</span>
                </button>
              </div>
            )}

            {/* Project Header Card */}
            <section className="rounded-lg border border-[#E5E7EB] bg-white p-5 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="min-w-0 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <h1 className="text-lg font-semibold text-[#0A0A0A]">
                      {project.name}
                    </h1>
                    <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                      Manual · {draft.runtime}
                    </span>
                    <span className="rounded border border-[#E5E7EB] bg-[#F7F8FA] px-1.5 py-0.5 font-mono text-[10px] text-[#64748B]">
                      {draft.source_mode === "workspace" ? "Live Workspace" : "Git Ref"}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-[#64748B]">
                    {project.repo_url && <span>{project.repo_url}</span>}
                    <span className="inline-flex items-center gap-1">
                      <GitBranch className="h-3 w-3" />
                      {draft.branch || project.default_branch}
                    </span>
                    {deployment?.url && (
                      <span className="inline-flex items-center gap-1.5">
                        <a
                          href={deployment.url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 text-[#0891B2] hover:underline"
                        >
                          <span>{deployment.url}</span>
                          <ExternalLink className="h-3 w-3" />
                        </a>
                        <button
                          type="button"
                          onClick={async () => {
                            const ok = await copyTextToClipboard(deployment.url);
                            if (ok) {
                              setCopiedUrl(true);
                              setTimeout(() => setCopiedUrl(false), 1500);
                            }
                          }}
                          className="inline-flex h-5 items-center gap-1 rounded border border-[#E5E7EB] bg-[#F7F8FA] px-1.5 text-[10px] text-[#64748B] hover:text-[#0A0A0A]"
                        >
                          {copiedUrl ? (
                            <>
                              <Check className="h-2.5 w-2.5 text-[#16A34A]" />
                              <span>Copied</span>
                            </>
                          ) : (
                            <>
                              <ClipboardCopy className="h-2.5 w-2.5" />
                              <span>Copy</span>
                            </>
                          )}
                        </button>
                      </span>
                    )}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={() => setShowSecretsModal(true)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#0A0A0A] hover:bg-[#F7F8FA]"
                  >
                    <KeyRound className="h-3.5 w-3.5 text-[#64748B]" />
                    <span>Env Secrets ({project.secret_count ?? 0})</span>
                  </button>
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    onClick={() => void handleSaveConfig()}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#0A0A0A] hover:bg-[#F7F8FA] disabled:opacity-50"
                  >
                    {busyAction === "save" ? "Saving..." : "Save Config"}
                  </button>
                  <button
                    type="button"
                    disabled={busyAction !== null || Boolean(validationError)}
                    onClick={() => void handleDeployNow()}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#0891B2] px-3.5 text-xs font-semibold text-white hover:bg-[#0E7490] disabled:opacity-50"
                  >
                    {busyAction === "deploy" ? (
                      <>
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        <span>Deploying...</span>
                      </>
                    ) : (
                      <>
                        <Rocket className="h-3.5 w-3.5" />
                        <span>Deploy Now</span>
                      </>
                    )}
                  </button>
                </div>
              </div>

              {/* Subdomain & Hosting Mode */}
              <div className="grid grid-cols-1 gap-3 border-t border-[#E5E7EB] pt-3 sm:grid-cols-3">
                <div>
                  <label
                    htmlFor="project-overview-subdomain"
                    className="block text-[11px] font-medium text-[#64748B]"
                  >
                    Production Subdomain
                  </label>
                  <div className="mt-1 flex items-center overflow-hidden rounded-md border border-[#E5E7EB] bg-white">
                    <input
                      id="project-overview-subdomain"
                      type="text"
                      value={subdomain}
                      onChange={(e) => setSubdomain(e.target.value)}
                      placeholder={project.slug}
                      className="h-8 w-full px-2.5 font-mono text-xs text-[#0A0A0A] focus:outline-none"
                    />
                    {deployBaseDomain && (
                      <span className="border-l border-[#E5E7EB] bg-[#F7F8FA] px-2 py-1.5 font-mono text-[11px] text-[#64748B]">
                        .{deployBaseDomain}
                      </span>
                    )}
                  </div>
                </div>

                <div>
                  <span className="block text-[11px] font-medium text-[#64748B]">
                    Hosting Mode
                  </span>
                  <div className="mt-1 inline-flex w-full rounded-md border border-[#E5E7EB] bg-[#F7F8FA] p-0.5">
                    <button
                      type="button"
                      onClick={() => setHostingMode("scale_to_zero")}
                      className={`flex-1 rounded px-2.5 py-1 text-xs font-medium ${
                        hostingMode === "scale_to_zero"
                          ? "border border-[#A5F3FC] bg-[#ECFEFF] text-[#0E7490]"
                          : "text-[#64748B] hover:text-[#0A0A0A]"
                      }`}
                    >
                      Scale-to-Zero
                    </button>
                    <button
                      type="button"
                      onClick={() => setHostingMode("always_on")}
                      className={`flex-1 rounded px-2.5 py-1 text-xs font-medium ${
                        hostingMode === "always_on"
                          ? "bg-[#0A0A0A] text-white"
                          : "text-[#64748B] hover:text-[#0A0A0A]"
                      }`}
                    >
                      Always-On
                    </button>
                  </div>
                </div>

                <div>
                  <label
                    htmlFor="project-overview-idle"
                    className="block text-[11px] font-medium text-[#64748B]"
                  >
                    Idle Sleep (minutes)
                  </label>
                  <select
                    id="project-overview-idle"
                    disabled={hostingMode === "always_on"}
                    value={idleSleepMinutes}
                    onChange={(e) => setIdleSleepMinutes(Number(e.target.value) || 15)}
                    className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] disabled:bg-[#F7F8FA] disabled:text-[#64748B]"
                  >
                    <option value={5}>5m</option>
                    <option value={15}>15m</option>
                    <option value={30}>30m</option>
                    <option value={60}>60m</option>
                  </select>
                </div>
              </div>
            </section>

            {(error || notice) && (
              <div>
                {error && (
                  <div className="flex items-start gap-2 rounded-md border border-[#FECACA] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <span>{error}</span>
                  </div>
                )}
                {notice && !error && (
                  <div className="flex items-start gap-2 rounded-md border border-[#A5F3FC] bg-[#ECFEFF] px-3 py-2 text-xs text-[#0E7490]">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <span>{notice}</span>
                  </div>
                )}
              </div>
            )}

            {/* Saved Manual Deploy Config Form */}
            <ManualDeployConfigForm
              title="Manual Build & Runtime Configuration"
              value={draft}
              onChange={setDraft}
              showBranch={true}
              showSourceMode={true}
              showEnvVars={true}
              validationError={validationError}
            />

            {/* Release History */}
            <section className="rounded-lg border border-[#E5E7EB] bg-white p-5">
              <div className="mb-3 flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-semibold text-[#0A0A0A]">
                  <History className="h-3.5 w-3.5 text-[#64748B]" />
                  <span>Release History</span>
                </div>
                {deployment && (
                  <span className="font-mono text-[11px] text-[#64748B]">
                    {deployment.releases.length} release{deployment.releases.length === 1 ? "" : "s"}
                  </span>
                )}
              </div>

              {!deployment || deployment.releases.length === 0 ? (
                <div className="rounded-md border border-dashed border-[#E5E7EB] bg-[#F7F8FA] p-5 text-center text-xs text-[#64748B]">
                  No deployments yet. Review your manual commands above and click{" "}
                  <span className="font-semibold text-[#0A0A0A]">Deploy Now</span>.
                </div>
              ) : (
                <div className="divide-y divide-[#E5E7EB] overflow-hidden rounded-md border border-[#E5E7EB]">
                  {deployment.releases.map((rel) => {
                    const isActive = rel.id === deployment.active_release_id;
                    const canPromote =
                      !isActive &&
                      (rel.status === "superseded" ||
                        rel.status === "stopped" ||
                        rel.status === "live");
                    return (
                      <div
                        key={rel.id}
                        className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center gap-2.5">
                          <span className="font-mono font-semibold text-[#0A0A0A]">
                            v{rel.version}
                          </span>
                          <span
                            className={`rounded border px-1.5 py-0.5 text-[10px] font-medium ${
                              isActive
                                ? "border-[#BBF7D0] bg-[#F0FDF4] text-[#15803D]"
                                : rel.status === "failed"
                                  ? "border-[#FECACA] bg-[#FEF2F2] text-[#DC2626]"
                                  : "border-[#E5E7EB] bg-[#F7F8FA] text-[#64748B]"
                            }`}
                          >
                            {isActive ? "Active" : rel.status}
                          </span>
                          {rel.commit_sha && (
                            <span className="font-mono text-[11px] text-[#64748B]">
                              @{rel.commit_sha.slice(0, 7)}
                            </span>
                          )}
                          {rel.branch && (
                            <span className="font-mono text-[11px] text-[#64748B]">
                              {rel.branch}
                            </span>
                          )}
                          {rel.commit_message && (
                            <span className="max-w-xs truncate text-[#64748B]">
                              {rel.commit_message}
                            </span>
                          )}
                        </div>

                        <div className="flex items-center gap-2">
                          {canPromote && (
                            <button
                              type="button"
                              disabled={busyAction !== null}
                              onClick={() => void handlePromote(rel)}
                              className="inline-flex h-7 items-center gap-1 rounded border border-[#E5E7EB] bg-white px-2.5 text-[11px] font-medium text-[#0A0A0A] hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
                            >
                              <RotateCcw className="h-3 w-3" />
                              <span>
                                {busyAction === `promote-${rel.id}` ? "Promoting..." : "Promote"}
                              </span>
                            </button>
                          )}
                          <Link
                            href={`/projects/${projectId}/deployments/${rel.id}`}
                            className="inline-flex h-7 items-center rounded border border-[#E5E7EB] bg-white px-2.5 text-[11px] font-medium text-[#64748B] hover:text-[#0A0A0A]"
                          >
                            View Logs
                          </Link>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          </>
        )}
      </main>

      {showSecretsModal && project && (
        <ProjectSecretsModal
          projectId={project.id}
          projectName={project.name}
          workspaceStatus={project.workspace_status}
          isOpen={true}
          onClose={() => setShowSecretsModal(false)}
          onSecretsChanged={(count) =>
            setProject((prev) => (prev ? { ...prev, secret_count: count } : prev))
          }
        />
      )}
    </div>
  );
}
