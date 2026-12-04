"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  ArrowRight,
  ExternalLink,
  FolderGit2,
  GitBranch,
  LogOut,
  RefreshCw,
  Square,
  Terminal,
} from "lucide-react";
import { AuthGate } from "../components/AuthGate";
import { ErrorBoundary } from "../components/ErrorBoundary";
import { RepoForm } from "../components/RepoForm";
import {
  HealthData,
  SandboxSession,
  getApiHttpBase,
  readApiJson,
  statusBadgeStyle,
} from "../components/types";
import { apiFetch } from "../lib/auth-client";

export default function HomePage() {
  return (
    <ErrorBoundary>
      <AuthGate>
        {({ user, onLogout }) => <HomeDashboard userId={user.user_id} onLogout={onLogout} />}
      </AuthGate>
    </ErrorBoundary>
  );
}

function HomeDashboard({
  userId,
  onLogout,
}: {
  userId: string;
  onLogout: () => Promise<void>;
}) {
  const router = useRouter();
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
    const loop = async () => {
      const ok = await pollHealth(false);
      if (!active) return;
      if (ok) {
        void fetchSessions(false);
      }
      timerRef.current = setTimeout(() => {
        void loop();
      }, ok ? 10000 : 3000);
    };
    void loop();
    return () => {
      active = false;
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [pollHealth, fetchSessions]);

  const handleSessionCreated = (session: SandboxSession) => {
    router.push(`/session/${session.session_id}`);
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
    <div className="flex min-h-screen flex-col bg-[#FFFFFF] text-[#18181B]">
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-[#E4E4E7] bg-[#FFFFFF] px-4 sm:px-6">
        <div className="flex items-center gap-2.5">
          <svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
            <line x1="6" y1="5.5" x2="6" y2="14.5" stroke="#18181B" strokeWidth="1.6" strokeLinecap="round" />
            <path d="M6 12C6 9.5 14 10 14 7.5" stroke="#0891B2" strokeWidth="1.6" strokeLinecap="round" />
            <circle cx="6" cy="4.5" r="2.2" fill="#FFFFFF" stroke="#18181B" strokeWidth="1.6" />
            <circle cx="6" cy="15.5" r="2.2" fill="#FFFFFF" stroke="#18181B" strokeWidth="1.6" />
            <circle cx="14" cy="6.5" r="2.4" fill="#0891B2" />
          </svg>
          <span className="text-sm font-semibold tracking-tight text-[#18181B]">branchbox</span>
          <span className="hidden rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#52525B] sm:inline">
            ephemeral runner
          </span>
        </div>

        <div className="flex items-center gap-2.5">
          {activeSessions.length > 0 && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-[#0891B2]/30 bg-[#0891B2]/10 px-2.5 py-1 font-mono text-[11px] font-medium text-[#0891B2]">
              <span className="h-1.5 w-1.5 rounded-full bg-[#0891B2]" />
              {activeSessions.length} active sandbox{activeSessions.length === 1 ? "" : "es"}
            </span>
          )}
          {health && !healthOffline && (
            <span className="hidden font-mono text-[11px] text-[#52525B] md:inline">
              {health.max_concurrent_builds} build slot{health.max_concurrent_builds === 1 ? "" : "s"} · {health.sandbox_ttl_minutes}m TTL
            </span>
          )}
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
            className="inline-flex items-center gap-1.5 rounded-full border border-[#E4E4E7] bg-[#F4F4F5] px-2.5 py-1 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2]"
          >
            <span
              className={`h-2 w-2 rounded-full ${
                healthOffline ? "bg-[#DC2626]" : systemHealthy ? "bg-[#0891B2]" : "bg-[#52525B]"
              }`}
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
              <RefreshCw className={`h-3 w-3 text-[#52525B] ${isChecking ? "animate-spin" : ""}`} />
            )}
          </button>

          {!userId.startsWith("guest:") && !userId.startsWith("local:") && (
            <>
              <span className="hidden rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 font-mono text-[10.5px] text-[#52525B] sm:inline">
                {userId}
              </span>
              <button
                type="button"
                onClick={() => void onLogout()}
                title="Sign out"
                className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#52525B] hover:border-[#DC2626]/40 hover:text-[#B91C1C]"
              >
                <LogOut className="h-3 w-3" />
                <span className="hidden sm:inline">Sign out</span>
              </button>
            </>
          )}
        </div>
      </header>

      <main className="flex flex-1 flex-col items-center justify-center gap-5 bg-[#F4F4F5] px-4 py-8 sm:p-6">
        <div className="w-full max-w-3xl rounded-xl border border-[#E4E4E7] bg-[#FFFFFF] p-6 shadow-sm sm:p-8">
          {healthOffline && (
            <div
              role="status"
              className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-2 text-xs text-[#B91C1C]"
            >
              <span>
                Orchestrator control plane is currently unreachable
                {healthError ? ` (${healthError})` : ""}. Retrying automatically...
              </span>
              <button
                type="button"
                onClick={() => void pollHealth(true)}
                disabled={isChecking}
                className="rounded border border-[#DC2626]/30 bg-[#FFFFFF] px-2 py-0.5 font-mono text-[11px] font-medium text-[#B91C1C] hover:bg-[#FEF2F2] disabled:opacity-50"
              >
                {isChecking ? "Checking..." : "Retry now"}
              </button>
            </div>
          )}

          <div className="mb-6">
            <div className="inline-flex items-center gap-1.5 rounded-full border border-[#0891B2]/30 bg-[#0891B2]/10 px-2.5 py-0.5 font-mono text-[10.5px] font-medium text-[#0891B2]">
              Ephemeral Branch Sandboxes
            </div>
            <h1 className="mt-3 text-xl font-semibold tracking-tight text-[#18181B]">
              Launch any Git branch in an isolated live environment
            </h1>
            <p className="mt-1.5 text-xs leading-relaxed text-[#52525B]">
              Paste any repository URL from GitHub, GitLab, Bitbucket, or Codeberg, choose a branch,
              and spin up an isolated sandbox on{" "}
              <code className="rounded bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[11px] text-[#18181B]">
                *.{health?.base_domain || "localtest.me"}
              </code>
              . Compare branches side-by-side, replay API calls, and inspect code diffs live.
            </p>
          </div>

          <RepoForm onSessionCreated={handleSessionCreated} />

          <div className="mt-6 grid grid-cols-1 gap-3 border-t border-[#E4E4E7] pt-5 text-[11px] text-[#52525B] sm:grid-cols-3">
            <div className="rounded-md border border-[#E4E4E7] bg-[#F4F4F5]/70 p-3.5">
              <div className="font-mono font-medium text-[#18181B]">1. Isolated Containers</div>
              <div className="mt-1 leading-relaxed">
                Each branch runs in an internal-network sandbox with read-only rootfs, dropped capabilities, and automatic TTL cleanup.
              </div>
            </div>
            <div className="rounded-md border border-[#E4E4E7] bg-[#F4F4F5]/70 p-3.5">
              <div className="font-mono font-medium text-[#18181B]">2. Full-Stack &amp; Polyglot</div>
              <div className="mt-1 leading-relaxed">
                Supports Dockerfiles, Compose stacks, Next.js, Python, Go, and Rust with automatic runtime detection and env hydration.
              </div>
            </div>
            <div className="rounded-md border border-[#E4E4E7] bg-[#F4F4F5]/70 p-3.5">
              <div className="font-mono font-medium text-[#18181B]">3. Compare &amp; Debug Live</div>
              <div className="mt-1 leading-relaxed">
                Preview branches side-by-side, diff HTTP responses in real time, inspect Git diffs, and attach an interactive PTY shell.
              </div>
            </div>
          </div>
        </div>

        {sessions.length > 0 && (
          <div className="w-full max-w-3xl rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-5">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <FolderGit2 className="h-4 w-4 text-[#0891B2]" />
                <h2 className="text-xs font-semibold uppercase tracking-wide text-[#18181B]">
                  Your Active &amp; Recent Sandboxes ({sessions.length})
                </h2>
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void fetchSessions(true)}
                  disabled={sessionsLoading}
                  title="Refresh sandbox list"
                  className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#52525B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
                >
                  <RefreshCw className={`h-3 w-3 ${sessionsLoading ? "animate-spin" : ""}`} />
                  <span>Refresh</span>
                </button>

                {activeSessions.length > 0 && (
                  <button
                    type="button"
                    onClick={() => void handleStopAllActive()}
                    disabled={stoppingAll}
                    title="Stop and remove all active sandboxes"
                    className="inline-flex h-7 items-center gap-1 rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-2.5 text-[11px] font-medium text-[#B91C1C] transition-colors hover:bg-[#FEE2E2] disabled:opacity-50"
                  >
                    <Square className="h-3 w-3" />
                    <span>{stoppingAll ? "Stopping All..." : "Stop All Active"}</span>
                  </button>
                )}
              </div>
            </div>

            {sessionActionError && (
              <div className="mb-2 rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-1.5 text-[11px] text-[#B91C1C]">
                {sessionActionError}
              </div>
            )}

            <div className="space-y-2">
              {sessions.slice(0, 8).map((sess) => {
                const isRunning = sess.status === "running";
                const isStopped = sess.status === "stopped";
                const isStoppingThis = Boolean(stoppingIds[sess.session_id]);

                return (
                  <div
                    key={sess.session_id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#E4E4E7] bg-[#F4F4F5]/60 px-3 py-2"
                  >
                    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
                      <span
                        className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase ${statusBadgeStyle(
                          sess.status
                        )}`}
                      >
                        {sess.status}
                      </span>

                      <Link
                        href={`/session/${sess.session_id}`}
                        className="truncate font-mono text-xs font-semibold text-[#18181B] hover:text-[#0891B2]"
                      >
                        {sess.owner}/{sess.repo_name}
                      </Link>

                      <span className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10.5px] text-[#52525B]">
                        <GitBranch className="h-3 w-3 text-[#0891B2]" />
                        {sess.instances.map((i) => i.branch_name).join(", ")}
                      </span>

                      <span className="font-mono text-[10px] text-[#71717A]">
                        #{sess.session_id}
                      </span>
                    </div>

                    <div className="flex items-center gap-1.5">
                      {isRunning && (
                        <>
                          <a
                            href={sess.preview_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            title={`Open ${sess.preview_url}`}
                            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
                          >
                            <ExternalLink className="h-3 w-3" />
                            <span className="hidden sm:inline">App</span>
                          </a>

                          <Link
                            href={`/session/${sess.session_id}?tab=terminal`}
                            title="Open interactive Linux terminal"
                            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
                          >
                            <Terminal className="h-3 w-3 text-[#0891B2]" />
                            <span className="hidden sm:inline">Terminal</span>
                          </Link>
                        </>
                      )}

                      {!isStopped && (
                        <button
                          type="button"
                          onClick={() => void handleStopSession(sess.session_id)}
                          disabled={isStoppingThis}
                          title="Stop and destroy sandbox"
                          className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#B91C1C] transition-colors hover:border-[#DC2626] hover:bg-[#FEF2F2] disabled:opacity-50"
                        >
                          <Square className="h-3 w-3" />
                          <span className="hidden sm:inline">
                            {isStoppingThis ? "Stopping..." : "Stop"}
                          </span>
                        </button>
                      )}

                      <Link
                        href={`/session/${sess.session_id}`}
                        className="inline-flex h-7 items-center gap-1 rounded bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490]"
                      >
                        <span>{isStopped ? "Inspect Logs" : "Open"}</span>
                        <ArrowRight className="h-3 w-3" />
                      </Link>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </main>
    </div>
  );
}
