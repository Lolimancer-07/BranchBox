"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  FolderArchive,
  GitBranch,
  Github,
  HardDrive,
  KeyRound,
  LifeBuoy,
  Moon,
  Play,
  Plus,
  RefreshCw,
  Rocket,
  Trash2,
  X,
} from "lucide-react";

import AccountMenu from "./AccountMenu";
import { BrandLogo } from "./BrandLogo";
import GitHubRepoImportPanel from "./GitHubRepoImportPanel";
import { getSupportMailtoHref, SUPPORT_EMAIL } from "../lib/support";
import ProjectDeploymentsModal from "./ProjectDeploymentsModal";
import ProjectSecretsModal from "./ProjectSecretsModal";
import { RepoForm } from "./RepoForm";
import type {
  AuthConfigResponse,
  AuthUserResponse,
  ProjectResponse,
  SandboxSession,
} from "./types";
import {
  deleteProject,
  getGitHubLoginUrl,
  isGitHubAccountUser,
  listProjects,
  sleepProject,
  wakeProject,
} from "../lib/projects-client";

interface ProjectsDashboardProps {
  user: AuthUserResponse;
  authConfig?: AuthConfigResponse | null;
  onLogout: () => Promise<void>;
  initialProjects?: ProjectResponse[];
  onNavigate?: (url: string) => void;
}

export function formatRelativeTimestamp(iso?: string | null): string {
  if (!iso) return "just now";
  const ts = new Date(iso).getTime();
  if (!Number.isFinite(ts)) return "unknown";
  const diffSec = Math.max(0, Math.round((Date.now() - ts) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  return `${Math.floor(diffHr / 24)}d ago`;
}

export function WorkspaceStatusBadge({ status }: { status: string }) {
  const normalized = status.toLowerCase();
  if (normalized === "running") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#BBF7D0] bg-[#F0FDF4] px-2 py-0.5 text-[11px] font-medium text-[#15803D]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#16A34A]" />
        Running
      </span>
    );
  }
  if (normalized === "starting") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 text-[11px] font-medium text-[#0E7490]">
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#0891B2]" />
        Starting
      </span>
    );
  }
  if (normalized === "error") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#FECACA] bg-[#FEF2F2] px-2 py-0.5 text-[11px] font-medium text-[#DC2626]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#DC2626]" />
        Error
      </span>
    );
  }
  if (normalized === "stopped") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 text-[11px] font-medium text-[#475569]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#94A3B8]" />
        Stopped
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 text-[11px] font-medium text-[#475569]">
      <span className="h-1.5 w-1.5 rounded-full bg-[#64748B]" />
      Sleeping
    </span>
  );
}

export default function ProjectsDashboard({
  user,
  authConfig,
  onLogout,
  initialProjects,
  onNavigate,
}: ProjectsDashboardProps) {
  const router = useRouter();
  const isGitHubUser = isGitHubAccountUser(user);
  const canUsePersistent =
    isGitHubUser ||
    user.auth_provider === "passcode" ||
    user.auth_provider === "admin";

  const [projects, setProjects] = useState<ProjectResponse[]>(
    initialProjects ?? []
  );
  const [isLoading, setIsLoading] = useState(!initialProjects);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showNewProject, setShowNewProject] = useState(false);
  const [busyProjectId, setBusyProjectId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [secretsProject, setSecretsProject] = useState<ProjectResponse | null>(null);
  const [deployProject, setDeployProject] = useState<ProjectResponse | null>(null);

  const navigate = useCallback(
    (url: string) => {
      if (onNavigate) {
        onNavigate(url);
      } else {
        router.push(url);
      }
    },
    [onNavigate, router]
  );

  const fetchProjects = useCallback(
    async (silent = false) => {
      if (!canUsePersistent) {
        setIsLoading(false);
        return;
      }
      if (!silent) setIsRefreshing(true);
      try {
        const items = await listProjects();
        setProjects(items);
        setError(null);
      } catch (err) {
        setError(
          err instanceof Error ? err.message : "Failed to load saved projects."
        );
      } finally {
        setIsLoading(false);
        setIsRefreshing(false);
      }
    },
    [canUsePersistent]
  );

  useEffect(() => {
    if (initialProjects || !canUsePersistent) return;
    let active = true;
    void listProjects()
      .then((items) => {
        if (!active) return;
        setProjects(items);
        setError(null);
      })
      .catch((err) => {
        if (!active) return;
        setError(
          err instanceof Error ? err.message : "Failed to load saved projects."
        );
      })
      .finally(() => {
        if (active) setIsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [canUsePersistent, initialProjects]);

  function openProjectWorkspace(project: ProjectResponse) {
    if (project.active_session_id) {
      navigate(
        `/session/${project.active_session_id}?project=${encodeURIComponent(project.id)}`
      );
      return;
    }
    void handleWake(project);
  }

  async function handleWake(project: ProjectResponse) {
    setBusyProjectId(project.id);
    setError(null);
    try {
      const updated = await wakeProject(project.id);
      setProjects((prev) =>
        prev.map((p) => (p.id === project.id ? updated : p))
      );
      if (updated.active_session_id) {
        navigate(
          `/session/${updated.active_session_id}?project=${encodeURIComponent(updated.id)}`
        );
      }
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : `Failed to wake '${project.name}'.`
      );
    } finally {
      setBusyProjectId(null);
    }
  }

  async function handleSleep(project: ProjectResponse) {
    setBusyProjectId(project.id);
    setError(null);
    try {
      const updated = await sleepProject(project.id);
      setProjects((prev) =>
        prev.map((p) => (p.id === project.id ? updated : p))
      );
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : `Failed to sleep '${project.name}'.`
      );
    } finally {
      setBusyProjectId(null);
    }
  }

  async function handleDelete(project: ProjectResponse) {
    setBusyProjectId(project.id);
    setError(null);
    try {
      await deleteProject(project.id);
      setProjects((prev) => prev.filter((p) => p.id !== project.id));
      setConfirmDeleteId(null);
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : `Failed to delete '${project.name}'.`
      );
    } finally {
      setBusyProjectId(null);
    }
  }

  function handleSessionCreated(session: SandboxSession) {
    navigate(`/session/${session.session_id}`);
  }

  function handleProjectCreated(project: ProjectResponse) {
    setProjects((prev) => [project, ...prev.filter((p) => p.id !== project.id)]);
    setShowNewProject(false);
    if (project.active_session_id) {
      navigate(
        `/session/${project.active_session_id}?project=${encodeURIComponent(project.id)}`
      );
    }
  }

  return (
    <div className="min-h-screen bg-[#FFFFFF] text-[#111827]">
      <header className="sticky top-0 z-30 h-12 border-b border-[#E5E7EB] bg-[#FFFFFF]">
        <div className="mx-auto flex h-full max-w-6xl items-center justify-between px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-2.5">
            <Link
              href="/"
              title="Return to BranchBox Home"
              className="inline-flex shrink-0 items-center rounded px-1 py-1 transition-colors hover:bg-[#F1F5F9]"
            >
              <BrandLogo />
            </Link>
            <span className="text-[#CBD5E1]">/</span>
            <span className="truncate text-[13px] font-medium text-[#111827]">
              My Projects
            </span>
          </div>

          <div className="flex items-center gap-2">
            <a
              href={getSupportMailtoHref("BranchBox Workspace Help")}
              title={`Email support (${SUPPORT_EMAIL})`}
              className="hidden sm:inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#64748B] hover:border-[#0891B2] hover:text-[#0891B2] transition-colors"
            >
              <LifeBuoy className="h-3.5 w-3.5" />
              <span>Help</span>
            </a>
            <Link
              href="/"
              className="hidden sm:inline-flex h-7 items-center rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#64748B] hover:text-[#111827] transition-colors"
            >
              Quick Preview
            </Link>
            <AccountMenu
              user={user}
              authConfig={authConfig}
              onLogout={onLogout}
              nextPath="/dashboard"
              compact
              showDashboardLink={false}
            />
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-6xl px-4 py-8 sm:px-6">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[#E5E7EB] pb-5">
          <div>
            <h1 className="text-xl font-semibold tracking-tight text-[#111827]">
              Saved Workspaces
            </h1>
            <p className="mt-1 text-xs text-[#64748B]">
              Persistent <code className="font-mono text-[#111827]">/workspace</code> storage,
              resumable <code className="font-mono text-[#111827]">tmux</code> terminals,
              encrypted secrets, and allowlisted <code className="font-mono text-[#111827]">git push</code>.
            </p>
          </div>

          {canUsePersistent && (
            <div className="flex items-center gap-2">
              <button
                type="button"
                aria-label="Refresh projects"
                disabled={isRefreshing}
                onClick={() => void fetchProjects(false)}
                className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-white text-[#64748B] hover:text-[#111827] disabled:opacity-50"
              >
                <RefreshCw
                  className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`}
                />
              </button>
              <button
                type="button"
                onClick={() => setShowNewProject((prev) => !prev)}
                className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#0891B2] px-3 text-xs font-medium text-white hover:bg-[#0E7490] transition-colors"
              >
                {showNewProject ? (
                  <>
                    <X className="h-3.5 w-3.5" />
                    <span>Close</span>
                  </>
                ) : (
                  <>
                    <Plus className="h-3.5 w-3.5" />
                    <span>New Project</span>
                  </>
                )}
              </button>
            </div>
          )}
        </div>

        {error && (
          <div className="mt-4 rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
            {error}
          </div>
        )}

        {!canUsePersistent ? (
          <div className="mt-8 rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-6 text-center">
            <h2 className="text-sm font-semibold text-[#111827]">
              Sign in with GitHub to manage persistent projects
            </h2>
            <p className="mx-auto mt-1.5 max-w-md text-xs text-[#64748B]">
              Saved workspaces keep your files, terminal scrollback, environment secrets,
              and scoped Git push credentials across browser refreshes and auto-sleep cycles.
            </p>
            <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
              {authConfig?.github_oauth_enabled !== false && (
                <a
                  href={getGitHubLoginUrl("/dashboard")}
                  className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#111827] px-3.5 text-xs font-medium text-white hover:bg-[#1F2937]"
                >
                  <Github className="h-3.5 w-3.5" />
                  <span>Sign in with GitHub</span>
                </a>
              )}
              <Link
                href="/"
                className="inline-flex h-8 items-center rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
              >
                Back to Quick Preview
              </Link>
            </div>
          </div>
        ) : (
          <>
            {showNewProject && (
              <section
                aria-label="Create persistent project"
                className="mt-5 rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-4"
              >
                <div className="mb-3 flex items-center justify-between">
                  <div>
                    <h2 className="text-xs font-semibold text-[#111827]">
                      Create Persistent Project
                    </h2>
                    <p className="text-[11px] text-[#64748B]">
                      Clone a GitHub repository or drop a local folder into a persistent{" "}
                      <code className="font-mono">/workspace</code> volume.
                    </p>
                  </div>
                </div>
                <RepoForm
                  onSessionCreated={handleSessionCreated}
                  isGitHubSignedIn={isGitHubUser}
                  githubOAuthEnabled={authConfig?.github_oauth_enabled}
                  defaultWorkspaceMode="persistent"
                  lockWorkspaceMode={true}
                  onProjectCreated={handleProjectCreated}
                  compact
                />
              </section>
            )}

            {isGitHubUser && (
              <div className="mt-5">
                <GitHubRepoImportPanel
                  enabled={isGitHubUser}
                  existingProjects={projects}
                  onProjectOpened={(proj) => {
                    setProjects((prev) => [
                      proj,
                      ...prev.filter((p) => p.id !== proj.id),
                    ]);
                  }}
                  onNavigate={onNavigate}
                  maxItems={12}
                />
              </div>
            )}

            <section className="mt-6" aria-label="Projects list">
              {isLoading ? (
                <div className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] px-4 py-10 text-center text-xs text-[#64748B]">
                  Loading saved workspaces...
                </div>
              ) : projects.length === 0 ? (
                <div className="rounded-lg border border-dashed border-[#CBD5E1] bg-[#F8FAFC] px-4 py-10 text-center">
                  <p className="text-sm font-medium text-[#111827]">
                    No persistent projects yet
                  </p>
                  <p className="mt-1 text-xs text-[#64748B]">
                    Launch your first saved repository or folder workspace to keep files and terminals across sessions.
                  </p>
                  {!showNewProject && (
                    <button
                      type="button"
                      onClick={() => setShowNewProject(true)}
                      className="mt-4 inline-flex h-8 items-center gap-1.5 rounded-md bg-[#0891B2] px-3 text-xs font-medium text-white hover:bg-[#0E7490]"
                    >
                      <Plus className="h-3.5 w-3.5" />
                      <span>New Project</span>
                    </button>
                  )}
                </div>
              ) : (
                <div className="overflow-hidden rounded-lg border border-[#E5E7EB] bg-white">
                  <div className="divide-y divide-[#E5E7EB]">
                    {projects.map((project) => {
                      const normalized = project.workspace_status.toLowerCase();
                      const isActive =
                        normalized === "running" || normalized === "starting";
                      const isBusy = busyProjectId === project.id;
                      const isConfirmingDelete = confirmDeleteId === project.id;

                      return (
                        <div
                          key={project.id}
                          className="flex flex-col gap-3 px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between hover:bg-[#F8FAFC]/60 transition-colors"
                        >
                          <div className="min-w-0 space-y-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <Link
                                href={`/projects/${project.id}`}
                                className="truncate text-sm font-semibold text-[#111827] hover:text-[#0891B2] hover:underline"
                              >
                                {project.name}
                              </Link>
                              <WorkspaceStatusBadge status={project.workspace_status} />
                              <span className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[10px] font-medium text-[#475569]">
                                {project.source_type === "upload" ? (
                                  <>
                                    <FolderArchive className="h-3 w-3 text-[#64748B]" />
                                    <span>Local Upload</span>
                                  </>
                                ) : (
                                  <>
                                    <Github className="h-3 w-3 text-[#64748B]" />
                                    <span>GitHub</span>
                                  </>
                                )}
                              </span>
                              <span className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-white px-1.5 py-0.5 font-mono text-[10px] text-[#111827]">
                                <GitBranch className="h-2.5 w-2.5 text-[#64748B]" />
                                {project.default_branch}
                              </span>
                              <span className="inline-flex items-center rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                                Manual · {project.runtime ?? "node20"}
                              </span>
                              {project.latest_commit_sha && !project.auto_deploy_on_push && (
                                <span
                                  title={project.latest_commit_message || undefined}
                                  className="inline-flex items-center gap-1 rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]"
                                >
                                  New commit available ·{" "}
                                  <span className="font-mono">
                                    @{project.latest_commit_sha.slice(0, 7)}
                                  </span>
                                </span>
                              )}
                            </div>

                            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[#64748B]">
                              <span className="font-mono">
                                Active {formatRelativeTimestamp(project.last_active_at || project.created_at)}
                              </span>
                              {typeof project.workspace_disk_mb === "number" && (
                                <span
                                  className={`inline-flex items-center gap-1 font-mono ${
                                    project.quota_warning ? "text-[#B45309]" : ""
                                  }`}
                                >
                                  <HardDrive className="h-3 w-3" />
                                  {project.workspace_disk_mb}
                                  {project.workspace_quota_mb
                                    ? ` / ${project.workspace_quota_mb}`
                                    : ""}{" "}
                                  MB
                                  {project.quota_warning && (
                                    <AlertTriangle className="h-3 w-3 text-[#D97706]" />
                                  )}
                                </span>
                              )}
                              <span>
                                {project.secret_count ?? 0}{" "}
                                {(project.secret_count ?? 0) === 1 ? "secret" : "secrets"}
                              </span>
                              {project.repo_url && (
                                <span className="max-w-[260px] truncate font-mono text-[10px]">
                                  {project.repo_url}
                                </span>
                              )}
                            </div>

                            {project.last_error && (
                              <p className="text-[11px] text-[#DC2626]">
                                {project.last_error}
                              </p>
                            )}
                          </div>

                          <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                            {isActive && project.active_session_id ? (
                              <>
                                <button
                                  type="button"
                                  disabled={isBusy}
                                  onClick={() => openProjectWorkspace(project)}
                                  className="inline-flex h-7 items-center gap-1 rounded-md border border-[#0891B2] bg-[#ECFEFF] px-2.5 text-xs font-medium text-[#0E7490] hover:bg-[#CFFAFE] disabled:opacity-50"
                                >
                                  <span>Open</span>
                                  <ArrowUpRight className="h-3.5 w-3.5" />
                                </button>
                                <button
                                  type="button"
                                  disabled={isBusy}
                                  onClick={() => void handleSleep(project)}
                                  className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#475569] hover:text-[#111827] disabled:opacity-50"
                                >
                                  <Moon className="h-3 w-3" />
                                  <span>{isBusy ? "Sleeping..." : "Sleep"}</span>
                                </button>
                              </>
                            ) : (
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void handleWake(project)}
                                className="inline-flex h-7 items-center gap-1 rounded-md bg-[#111827] px-2.5 text-xs font-medium text-white hover:bg-[#1F2937] disabled:opacity-50"
                              >
                                <Play className="h-3 w-3" />
                                <span>{isBusy ? "Waking..." : "Wake"}</span>
                              </button>
                            )}

                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => setSecretsProject(project)}
                              className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-50"
                            >
                              <KeyRound className="h-3 w-3 text-[#64748B]" />
                              <span>Env Secrets</span>
                            </button>

                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => setDeployProject(project)}
                              className="inline-flex h-7 items-center gap-1 rounded-md border border-[#0891B2] bg-[#ECFEFF] px-2.5 text-xs font-medium text-[#0E7490] hover:bg-[#CFFAFE] disabled:opacity-50"
                            >
                              <Rocket className="h-3 w-3 text-[#0891B2]" />
                              <span>Deploy Now</span>
                            </button>

                            {isConfirmingDelete ? (
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  disabled={isBusy}
                                  onClick={() => void handleDelete(project)}
                                  className="inline-flex h-7 items-center rounded-md border border-[#DC2626] bg-[#DC2626] px-2 text-xs font-medium text-white hover:bg-[#B91C1C] disabled:opacity-50"
                                >
                                  {isBusy ? "Deleting..." : "Confirm Delete"}
                                </button>
                                <button
                                  type="button"
                                  disabled={isBusy}
                                  onClick={() => setConfirmDeleteId(null)}
                                  className="inline-flex h-7 items-center rounded-md border border-[#E5E7EB] bg-white px-2 text-xs font-medium text-[#64748B] hover:text-[#111827]"
                                >
                                  Cancel
                                </button>
                              </div>
                            ) : (
                              <button
                                type="button"
                                aria-label={`Delete ${project.name}`}
                                disabled={isBusy}
                                onClick={() => setConfirmDeleteId(project.id)}
                                className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-[#E5E7EB] bg-white text-[#64748B] hover:border-[#FCA5A5] hover:text-[#DC2626] disabled:opacity-50"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </section>
          </>
        )}
      </main>

      {secretsProject && (
        <ProjectSecretsModal
          projectId={secretsProject.id}
          projectName={secretsProject.name}
          workspaceStatus={secretsProject.workspace_status}
          isOpen={true}
          onClose={() => setSecretsProject(null)}
          onSecretsChanged={(count) => {
            setProjects((prev) =>
              prev.map((p) =>
                p.id === secretsProject.id ? { ...p, secret_count: count } : p
              )
            );
          }}
          onRestartRequired={async () => {
            if (
              secretsProject.workspace_status === "running" ||
              secretsProject.workspace_status === "starting"
            ) {
              await handleSleep(secretsProject);
            }
            await handleWake(secretsProject);
          }}
        />
      )}
      {deployProject && (
        <ProjectDeploymentsModal
          projectId={deployProject.id}
          projectName={deployProject.name}
          defaultBranch={deployProject.default_branch}
          project={deployProject}
          isOpen={true}
          onProjectUpdated={(updatedProj) => {
            setProjects((prev) =>
              prev.map((p) => (p.id === updatedProj.id ? updatedProj : p))
            );
            setDeployProject(updatedProj);
          }}
          onClose={() => setDeployProject(null)}
        />
      )}
    </div>
  );
}
