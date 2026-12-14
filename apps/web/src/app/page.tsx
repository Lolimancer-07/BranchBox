"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  ArrowRight,
  Columns2,
  Layers,
  Mail,
  RefreshCw,
  Shield,
  Square,
} from "lucide-react";
import { getSupportMailtoHref, SUPPORT_EMAIL } from "../lib/support";
import { AuthGate } from "../components/AuthGate";
import AccountMenu from "../components/AccountMenu";
import { BrandLogo } from "../components/BrandLogo";
import { ErrorBoundary } from "../components/ErrorBoundary";
import GitHubRepoImportPanel from "../components/GitHubRepoImportPanel";
import { WorkspaceStatusBadge } from "../components/ProjectsDashboard";
import { RepoForm } from "../components/RepoForm";
import {
  AuthConfigResponse,
  AuthUserResponse,
  HealthData,
  ProjectResponse,
  SandboxSession,
  SessionAggregateStatus,
  getApiHttpBase,
  readApiJson,
} from "../components/types";
import { apiFetch } from "../lib/auth-client";
import {
  isGitHubAccountUser,
  listProjects,
  wakeProject,
} from "../lib/projects-client";

function homeSessionStatusMeta(status: SessionAggregateStatus): {
  label: string;
  dotClass: string;
  textClass: string;
} {
  switch (status) {
    case "running":
      return {
        label: "Running",
        dotClass: "bg-[#22C55E]",
        textClass: "text-[#15803D]",
      };
    case "failed":
      return {
        label: "Failed",
        dotClass: "bg-[#DC2626]",
        textClass: "text-[#DC2626]",
      };
    case "partial":
      return {
        label: "Partial",
        dotClass: "bg-[#F59E0B]",
        textClass: "text-[#B45309]",
      };
    case "initializing":
      return {
        label: "Building",
        dotClass: "bg-[#0891B2] animate-pulse",
        textClass: "text-[#0E7490]",
      };
    case "stopped":
    default:
      return {
        label: "Stopped",
        dotClass: "bg-[#CBD5E1]",
        textClass: "text-[#64748B]",
      };
  }
}

export default function HomePage() {
  return (
    <ErrorBoundary>
      <AuthGate>
        {({ user, onLogout, authConfig }) => (
          <HomeDashboard
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
          />
        )}
      </AuthGate>
    </ErrorBoundary>
  );
}

function HomeDashboard({
  user,
  authConfig,
  onLogout,
}: {
  user: AuthUserResponse;
  authConfig: AuthConfigResponse | null;
  onLogout: () => Promise<void>;
}) {
  const router = useRouter();
  const isGitHubUser = isGitHubAccountUser(user);
  const canUsePersistent =
    isGitHubUser ||
    user.auth_provider === "passcode" ||
    user.auth_provider === "admin";
  const [projects, setProjects] = useState<ProjectResponse[]>([]);
  const [wakingProjectId, setWakingProjectId] = useState<string | null>(null);
  const [health, setHealth] = useState<HealthData | null>(null);
  const [healthOffline, setHealthOffline] = useState(false);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [isChecking, setIsChecking] = useState(false);

  const [sessions, setSessions] = useState<SandboxSession[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [sessionActionError, setSessionActionError] = useState<string | null>(null);
  const [stoppingIds, setStoppingIds] = useState<Record<string, boolean>>({});
  const [stoppingAll, setStoppingAll] = useState(false);

  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const fetchSessions = useCallback(async (manual = false) => {
    if (manual) setSessionsLoading(true);
    try {
      const res = await apiFetch("/api/sessions");
      if (!res.ok) return;
      const data = (await res.json()) as SandboxSession[];
      setSessions(Array.isArray(data) ? data : []);
      setSessionActionError(null);
    } catch {
      // Transient list error retried on next interval
    } finally {
      if (manual) setSessionsLoading(false);
    }
  }, []);

  const pollHealth = useCallback(async (manual = false) => {
    if (manual) setIsChecking(true);
    const controller = new AbortController();
    const abortTimer = setTimeout(() => controller.abort(), 5000);
    try {
      const res = await fetch(`${getApiHttpBase()}/health`, {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => null);
        const detail =
          errBody && typeof errBody.detail === "string" ? errBody.detail : `HTTP ${res.status}`;
        throw new Error(detail);
      }
      const data = (await res.json()) as HealthData;
      setHealth(data);
      setHealthOffline(false);
      setHealthError(null);
      return true;
    } catch (err) {
      const msg =
        err instanceof Error
          ? err.name === "AbortError"
            ? "Health check timed out"
            : err.message
          : "Health endpoint unreachable";
      setHealthOffline(true);
      setHealthError(msg);
      return false;
    } finally {
      clearTimeout(abortTimer);
      if (manual) setIsChecking(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const loop = async (initial = false) => {
      if (initial) void fetchSessions(false);
      const ok = await pollHealth(false);
      if (!active) return;
      if (ok && !initial) void fetchSessions(false);
      timerRef.current = setTimeout(() => {
        void loop();
      }, ok ? 10000 : 3000);
    };
    void loop(true);
    return () => {
      active = false;
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [pollHealth, fetchSessions]);

  useEffect(() => {
    if (!canUsePersistent) return;
    let active = true;
    void listProjects()
      .then((items) => {
        if (active) setProjects(items);
      })
      .catch(() => {
        // Non-blocking on homepage
      });
    return () => {
      active = false;
    };
  }, [canUsePersistent]);

  const handleSessionCreated = (session: SandboxSession) => {
    router.push(`/session/${session.session_id}`);
  };

  const handleProjectCreated = (project: ProjectResponse) => {
    setProjects((prev) => [project, ...prev.filter((p) => p.id !== project.id)]);
    if (project.active_session_id) {
      router.push(
        `/session/${project.active_session_id}?project=${encodeURIComponent(project.id)}`
      );
      return;
    }
    router.push("/dashboard");
  };

  const handleOpenOrWakeProject = async (project: ProjectResponse) => {
    if (project.active_session_id) {
      router.push(
        `/session/${project.active_session_id}?project=${encodeURIComponent(project.id)}`
      );
      return;
    }
    setWakingProjectId(project.id);
    try {
      const woken = await wakeProject(project.id);
      if (woken.active_session_id) {
        router.push(
          `/session/${woken.active_session_id}?project=${encodeURIComponent(woken.id)}`
        );
      }
    } finally {
      setWakingProjectId(null);
    }
  };

  const handleStopSession = async (sessionId: string) => {
    setStoppingIds((prev) => ({ ...prev, [sessionId]: true }));
    setSessionActionError(null);
    try {
      const res = await apiFetch(`/api/sessions/${sessionId}`, { method: "DELETE" });
      await readApiJson(res, `Failed to stop session ${sessionId}.`);
      await fetchSessions(false);
    } catch (err) {
      setSessionActionError(err instanceof Error ? err.message : "Failed to stop session.");
    } finally {
      setStoppingIds((prev) => ({ ...prev, [sessionId]: false }));
    }
  };

  const activeSessions = useMemo(
    () => sessions.filter((s) => s.status !== "stopped"),
    [sessions]
  );

  const handleStopAllActive = async () => {
    if (activeSessions.length === 0) return;
    setStoppingAll(true);
    setSessionActionError(null);
    try {
      await Promise.allSettled(
        activeSessions.map((s) => apiFetch(`/api/sessions/${s.session_id}`, { method: "DELETE" }))
      );
      await fetchSessions(false);
    } catch (err) {
      setSessionActionError(err instanceof Error ? err.message : "Failed to stop all sessions.");
    } finally {
      setStoppingAll(false);
    }
  };

  const systemHealthy = !healthOffline && health?.status === "ok";

  return (
    <div className="flex min-h-screen flex-col bg-[#F8FAFC] text-[#111827]">
      {/* 1. Top Navigation Bar (48px height, full-width #FFFFFF, 1px bottom border #E5E7EB) */}
      <header className="flex h-12 w-full shrink-0 items-center justify-between border-b border-[#E5E7EB] bg-[#FFFFFF] px-4 sm:px-6">
        <Link
          href="/"
          className="inline-flex items-center rounded px-1 py-1 transition-colors duration-100 hover:bg-[#F1F5F9] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
        >
          <BrandLogo />
        </Link>

        <div className="flex items-center gap-3">
          {health && !healthOffline && (
            <span className="hidden font-mono text-[11px] tabular-nums text-[#64748B] sm:inline">
              {health.max_concurrent_builds} build slot
              {health.max_concurrent_builds === 1 ? "" : "s"} · {health.sandbox_ttl_minutes}m TTL
              {activeSessions.length > 0 ? ` · ${activeSessions.length} active` : ""}
            </span>
          )}

          <div className="hidden h-3.5 w-px bg-[#E5E7EB] sm:block" aria-hidden="true" />

          <button
            type="button"
            onClick={() => {
              void pollHealth(true);
              void fetchSessions(true);
            }}
            title={
              healthOffline
                ? `${healthError || "Orchestrator unreachable"} — click to retry`
                : "Control plane status — click to refresh"
            }
            className="inline-flex items-center gap-2 rounded px-1.5 py-1 text-[12px] font-medium text-[#111827] transition-colors duration-100 hover:bg-[#F1F5F9] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
            role="status"
          >
            <span
              className={`h-2 w-2 shrink-0 rounded-full ${
                healthOffline
                  ? "bg-[#DC2626]"
                  : systemHealthy
                  ? "bg-[#22C55E]"
                  : "bg-[#F59E0B]"
              }`}
              aria-hidden="true"
            />
            <span>
              {healthOffline
                ? "System Offline"
                : systemHealthy
                ? "System Online"
                : health
                ? "System Degraded"
                : "Connecting..."}
            </span>
            {(healthOffline || isChecking) && (
              <RefreshCw
                className={`h-3 w-3 text-[#64748B] ${isChecking ? "animate-spin" : ""}`}
              />
            )}
          </button>

          <div className="h-3.5 w-px bg-[#E5E7EB]" aria-hidden="true" />
          <AccountMenu
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
            nextPath="/"
            compact
          />
        </div>
      </header>

      {/* Single Centered Column (max-width 840px, generous whitespace) */}
      <main className="mx-auto flex w-full max-w-[840px] flex-1 flex-col gap-8 px-6 py-8">
        {healthOffline && (
          <div
            role="status"
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]"
          >
            <span>
              Orchestrator control plane is currently unreachable
              {healthError ? ` (${healthError})` : ""}. Retrying automatically...
            </span>
            <button
              type="button"
              onClick={() => void pollHealth(true)}
              disabled={isChecking}
              className="rounded border border-[#DC2626]/30 bg-[#FFFFFF] px-2 py-0.5 font-mono text-[11px] font-medium text-[#DC2626] hover:bg-[#FEF2F2] disabled:opacity-50"
            >
              {isChecking ? "Checking..." : "Retry now"}
            </button>
          </div>
        )}

        {/* 2. Hero & Command-Bar Launcher */}
        <section aria-label="Sandbox launcher" className="flex flex-col gap-6 pt-4">
          <div className="flex flex-col gap-2 text-center">
            <h1 className="text-[30px] font-semibold leading-[36px] tracking-[-0.02em] text-[#111827]">
              Launch any Git branch in an isolated sandbox
            </h1>
            <p className="text-[14px] leading-[20px] text-[#64748B]">
              Paste a GitHub, GitLab, Bitbucket, or Codeberg URL to preview branches side-by-side,
              replay API traffic, and inspect diffs live.
            </p>
          </div>

          <RepoForm
            onSessionCreated={handleSessionCreated}
            isGitHubSignedIn={isGitHubUser}
            githubOAuthEnabled={authConfig?.github_oauth_enabled}
            onProjectCreated={handleProjectCreated}
          />
        </section>

        {isGitHubAccountUser(user) && (
          <GitHubRepoImportPanel
            enabled={true}
            existingProjects={projects}
            onProjectOpened={(proj) =>
              setProjects((prev) => [
                proj,
                ...prev.filter((p) => p.id !== proj.id),
              ])
            }
            compact
            maxItems={6}
          />
        )}

        {canUsePersistent && projects.length > 0 && (
          <section
            aria-label="Saved workspaces"
            className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-4"
          >
            <div className="mb-3 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <h2 className="text-xs font-semibold text-[#111827]">
                  Saved Workspaces
                </h2>
                <span className="inline-flex h-5 items-center justify-center rounded border border-[#E5E7EB] bg-white px-1.5 font-mono text-[11px] text-[#64748B]">
                  {projects.length}
                </span>
              </div>
              <Link
                href="/dashboard"
                className="text-xs font-medium text-[#0891B2] hover:underline"
              >
                Open Dashboard →
              </Link>
            </div>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
              {projects.slice(0, 3).map((project) => (
                <div
                  key={project.id}
                  className="flex items-center justify-between gap-2 rounded-md border border-[#E5E7EB] bg-white px-3 py-2"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate text-xs font-medium text-[#111827]">
                        {project.name}
                      </span>
                      <WorkspaceStatusBadge status={project.workspace_status} />
                    </div>
                    <p className="mt-0.5 truncate font-mono text-[10px] text-[#64748B]">
                      {project.default_branch}
                    </p>
                  </div>
                  <button
                    type="button"
                    disabled={wakingProjectId === project.id}
                    onClick={() => void handleOpenOrWakeProject(project)}
                    className="shrink-0 rounded border border-[#E5E7EB] bg-white px-2 py-1 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
                  >
                    {wakingProjectId === project.id
                      ? "Waking..."
                      : project.active_session_id
                      ? "Open"
                      : "Wake"}
                  </button>
                </div>
              ))}
            </div>
          </section>
        )}

        {/* 3. Flat 3-Column Capability Strip (1px hairline top/bottom dividers) */}
        <section
          aria-label="Platform capabilities"
          className="grid grid-cols-1 gap-6 border-y border-[#E5E7EB] py-6 sm:grid-cols-3"
        >
          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
              <Shield className="h-4 w-4 text-[#111827]" aria-hidden="true" />
              <h2 className="text-[14px] font-semibold leading-[20px] tracking-[-0.01em] text-[#111827]">
                Isolated containers
              </h2>
            </div>
            <p className="text-[12px] leading-[16px] text-[#64748B]">
              Internal network, read-only rootfs, dropped capabilities, auto TTL cleanup.
            </p>
          </div>

          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
              <Layers className="h-4 w-4 text-[#111827]" aria-hidden="true" />
              <h2 className="text-[14px] font-semibold leading-[20px] tracking-[-0.01em] text-[#111827]">
                Full-stack &amp; polyglot
              </h2>
            </div>
            <p className="text-[12px] leading-[16px] text-[#64748B]">
              Dockerfiles, Compose, Next.js, Python, Go, and Rust with auto runtime detection.
            </p>
          </div>

          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
              <Columns2 className="h-4 w-4 text-[#111827]" aria-hidden="true" />
              <h2 className="text-[14px] font-semibold leading-[20px] tracking-[-0.01em] text-[#111827]">
                Compare &amp; debug live
              </h2>
            </div>
            <p className="text-[12px] leading-[16px] text-[#64748B]">
              Side-by-side branch previews, live HTTP traffic diffing, and interactive PTY shell.
            </p>
          </div>
        </section>

        {/* 4. Active & Recent Sandboxes Table */}
        {sessions.length > 0 && (
          <section aria-label="Active and recent sandboxes" className="flex flex-col gap-3">
            <div className="flex items-center justify-between gap-4">
              <div className="flex items-center gap-2">
                <h2 className="text-[12px] font-medium uppercase tracking-wider text-[#64748B]">
                  Active &amp; Recent Sandboxes
                </h2>
                <span className="inline-flex h-5 items-center justify-center rounded-[4px] border border-[#E5E7EB] bg-[#FFFFFF] px-2 font-mono text-[11px] tabular-nums text-[#64748B]">
                  {sessions.length}
                </span>
              </div>

              <div className="flex items-center gap-1.5">
                {activeSessions.length > 0 && (
                  <button
                    type="button"
                    onClick={() => void handleStopAllActive()}
                    disabled={stoppingAll}
                    title="Stop and remove all active sandboxes"
                    className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] font-medium text-[#DC2626] transition-colors hover:bg-[#FEF2F2] disabled:opacity-50"
                  >
                    <Square className="h-3 w-3" />
                    <span>{stoppingAll ? "Stopping..." : "Stop All"}</span>
                  </button>
                )}

                <button
                  type="button"
                  onClick={() => void fetchSessions(true)}
                  disabled={sessionsLoading}
                  title="Refresh sandbox list"
                  className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[#64748B] transition-colors duration-100 hover:bg-[#F1F5F9] hover:text-[#111827] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${sessionsLoading ? "animate-spin" : ""}`} />
                  <span className="text-[12px] font-medium">Refresh</span>
                </button>
              </div>
            </div>

            {sessionActionError && (
              <div className="rounded-md border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-1.5 text-[11px] text-[#DC2626]">
                {sessionActionError}
              </div>
            )}

            <div className="divide-y divide-[#E5E7EB] rounded-lg border border-[#E5E7EB] bg-[#FFFFFF]">
              {sessions.slice(0, 8).map((sess) => {
                const isStopped = sess.status === "stopped";
                const isUpload =
                  sess.source_type === "upload" || sess.repo_url.startsWith("upload://");
                const displayTitle = isUpload
                  ? sess.project_name || sess.repo_name
                  : `${sess.owner}/${sess.repo_name}`;
                const isStoppingThis = Boolean(stoppingIds[sess.session_id]);
                const statusMeta = homeSessionStatusMeta(sess.status);
                const branchSummary =
                  sess.instances.map((i) => i.branch_name).join(", ") || sess.base_branch;

                return (
                  <div
                    key={sess.session_id}
                    className="flex items-center justify-between gap-4 px-4 py-3"
                  >
                    <div className="flex min-w-0 items-center gap-3">
                      <span className="inline-flex w-20 shrink-0 items-center gap-2">
                        <span
                          className={`h-2 w-2 shrink-0 rounded-full ${statusMeta.dotClass}`}
                          aria-hidden="true"
                        />
                        <span className={`text-[12px] font-medium ${statusMeta.textClass}`}>
                          {statusMeta.label}
                        </span>
                      </span>

                      <Link
                        href={`/session/${sess.session_id}`}
                        className="truncate text-[14px] font-semibold tracking-[-0.01em] text-[#111827] hover:text-[#0891B2]"
                      >
                        {displayTitle}
                      </Link>

                      {isUpload && (
                        <span className="shrink-0 rounded-[4px] border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                          local upload
                        </span>
                      )}

                      <span
                        className={`shrink-0 rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 font-mono text-[11px] ${
                          isStopped ? "text-[#64748B]" : "text-[#111827]"
                        }`}
                      >
                        {branchSummary}
                      </span>

                      <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-[#64748B] sm:inline">
                        {sess.session_id.slice(0, 8)}
                      </span>
                    </div>

                    <div className="flex shrink-0 items-center gap-2">
                      {!isStopped && (
                        <button
                          type="button"
                          onClick={() => void handleStopSession(sess.session_id)}
                          disabled={isStoppingThis}
                          aria-label={`Stop ${displayTitle}`}
                          title="Stop sandbox"
                          className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#DC2626] transition-colors hover:bg-[#FEF2F2] disabled:opacity-50"
                        >
                          <Square className="h-3 w-3" />
                        </button>
                      )}

                      {!isStopped ? (
                        <Link
                          href={`/session/${sess.session_id}`}
                          className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-[#0891B2] bg-[#ECFEFF] px-3 text-[12px] font-medium text-[#0E7490] transition-colors duration-100 hover:bg-[#F1F5F9] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
                        >
                          <span>Open</span>
                          <ArrowRight className="h-3.5 w-3.5" />
                        </Link>
                      ) : (
                        <Link
                          href={`/session/${sess.session_id}`}
                          className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-3 text-[12px] font-medium text-[#64748B] transition-colors duration-100 hover:border-[#CBD5E1] hover:text-[#111827] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
                        >
                          <span>Inspect Logs</span>
                          <ArrowRight className="h-3.5 w-3.5" />
                        </Link>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
        )}

        {/* 5. Pricing & FAQ */}
        <section
          aria-label="Plans and FAQ"
          className="flex flex-col gap-5 border-t border-[#E5E7EB] pt-6"
        >
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div>
              <h2 className="text-[14px] font-semibold tracking-[-0.01em] text-[#111827]">
                Plans &amp; FAQ
              </h2>
              <p className="mt-0.5 text-[12px] text-[#64748B]">
                Zero-config sandboxes and production hosting with direct founder support.
              </p>
            </div>
            <a
              href={getSupportMailtoHref("BranchBox Pricing & Plan Question")}
              className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[#0891B2] hover:underline"
            >
              <Mail className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Questions? Email {SUPPORT_EMAIL}</span>
            </a>
          </div>

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-4">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-[13px] font-semibold text-[#111827]">Sandbox &amp; Hobby</h3>
                <span className="rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 font-mono text-[11px] font-medium text-[#111827]">
                  Free Tier
                </span>
              </div>
              <p className="mt-2 text-[12px] leading-[18px] text-[#64748B]">
                Isolated gVisor branch previews, local folder &amp; .zip uploads, saved workspaces,
                and scale-to-zero deployments under your account quota.
              </p>
            </div>

            <div className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-4">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-[13px] font-semibold text-[#111827]">Teams &amp; Dedicated</h3>
                <a
                  href={getSupportMailtoHref("BranchBox Team Quotas")}
                  className="rounded-[4px] border border-[#0891B2] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[11px] font-medium text-[#0E7490] hover:bg-[#CFFAFE]"
                >
                  Contact Support
                </a>
              </div>
              <p className="mt-2 text-[12px] leading-[18px] text-[#64748B]">
                Need higher active workspace limits, always-on production services, or custom domain
                assistance? Reach out at{" "}
                <a
                  href={getSupportMailtoHref("BranchBox Team Quotas")}
                  className="font-medium text-[#0891B2] hover:underline"
                >
                  {SUPPORT_EMAIL}
                </a>
                .
              </p>
            </div>
          </div>

          <div className="divide-y divide-[#E5E7EB] rounded-lg border border-[#E5E7EB] bg-[#FFFFFF]">
            <div className="px-4 py-3">
              <h3 className="text-[12px] font-semibold text-[#111827]">
                How does BranchBox isolate untrusted builds and apps?
              </h3>
              <p className="mt-1 text-[12px] leading-[18px] text-[#64748B]">
                Each preview and deployment runs in a read-only gVisor (runsc) container on an
                internal network with dropped Linux capabilities and allowlisted egress.
              </p>
            </div>
            <div className="px-4 py-3">
              <h3 className="text-[12px] font-semibold text-[#111827]">
                Need onboarding help or want to report a build issue?
              </h3>
              <p className="mt-1 text-[12px] leading-[18px] text-[#64748B]">
                Email our support desk at{" "}
                <a
                  href={getSupportMailtoHref("BranchBox Support Request")}
                  className="font-medium text-[#0891B2] hover:underline"
                >
                  {SUPPORT_EMAIL}
                </a>{" "}
                with your repository URL or deployment ID and we will help get it live.
              </p>
            </div>
          </div>
        </section>
      </main>

      <footer className="border-t border-[#E5E7EB] bg-[#F8FAFC]">
        <div className="mx-auto flex w-full max-w-[840px] flex-wrap items-center justify-between gap-3 px-6 py-4 text-[12px] text-[#64748B]">
          <div className="flex items-center gap-2">
            <span className="font-semibold text-[#111827]">branchbox</span>
            <span>· Isolated sandboxes &amp; production deployments</span>
          </div>
          <div className="flex items-center gap-4">
            <Link href="/dashboard" className="hover:text-[#111827]">
              Dashboard
            </Link>
            <a
              href={getSupportMailtoHref("BranchBox Support")}
              className="inline-flex items-center gap-1.5 font-medium text-[#0891B2] hover:underline"
            >
              <Mail className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{SUPPORT_EMAIL}</span>
            </a>
          </div>
        </div>
      </footer>
    </div>
  );
}
