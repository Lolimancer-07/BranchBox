"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { apiFetch } from "../lib/auth-client";
import { mark, measure } from "../lib/perf";
import {
  createGitProject,
  getProject,
  getProjectGitStatus,
  sleepProject,
  wakeProject,
} from "../lib/projects-client";
import { BranchBoxStreamClient, WsConnectionState } from "../lib/ws-client";
import { StreamLogItem } from "../components/MultiBranchLogDrawer";
import {
  BranchInfo,
  BranchesResponse,
  BranchStatus,
  BuildMode,
  DetectedStack,
  DiagnosticDetail,
  DiffResponse,
  ExtendSessionResponse,
  ResourceMetrics,
  ResourceProfile,
  RuntimeDeltaEvent,
  SandboxSession,
  SecurityPosture,
  ServiceHealth,
  SessionAggregateStatus,
  SessionOverrides,
  StageTimings,
  StreamEnvelope,
  GitStatusResponse,
  ManualDeployConfig,
  ProjectResponse,
  readApiJson,
} from "../components/types";

export type ViewMode = "split" | "diff" | "runtime" | "split_runtime" | "both" | "terminal";

export interface UseSessionWorkspaceOptions {
  projectId?: string | null;
  ideFile?: string | null;
  ideLine?: number | null;
}

export function useSessionWorkspace(
  sessionId: string,
  options?: UseSessionWorkspaceOptions
) {
  const router = useRouter();
  const explicitProjectId = options?.projectId ?? null;

  const [session, setSession] = useState<SandboxSession | null>(null);
  const [sessionError, setSessionError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [pollWarning, setPollWarning] = useState<string | null>(null);
  const [project, setProject] = useState<ProjectResponse | null>(null);
  const [isWakingProject, setIsWakingProject] = useState(false);
  const [projectError, setProjectError] = useState<string | null>(null);
  const [gitStatus, setGitStatus] = useState<GitStatusResponse | null>(null);
  const [isPuttingToSleep, setIsPuttingToSleep] = useState(false);
  const [isSavingPersistentProject, setIsSavingPersistentProject] = useState(false);
  const pollFailuresRef = useRef(0);
  const wakeTriggeredRef = useRef(false);

  const [viewMode, setViewMode] = useState<ViewMode>("split");
  const [diffSummary, setDiffSummary] = useState<DiffResponse | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [diffError, setDiffError] = useState<string | null>(null);
  const [diffTargetBranch, setDiffTargetBranch] = useState<string | null>(null);

  const [deltas, setDeltas] = useState<RuntimeDeltaEvent[]>([]);
  const [unreadDivergences, setUnreadDivergences] = useState(0);
  const [logs, setLogs] = useState<StreamLogItem[]>([]);
  const [wsState, setWsState] = useState<WsConnectionState>("idle");

  const [isStopping, setIsStopping] = useState(false);
  const [isExiting, setIsExiting] = useState(false);
  const [isRelaunching, setIsRelaunching] = useState(false);
  const [relaunchError, setRelaunchError] = useState<string | null>(null);
  const [isRetrying, setIsRetrying] = useState(false);
  const [retryError, setRetryError] = useState<string | null>(null);
  const [isRefreshing, setIsRefreshing] = useState(false);

  const [drawerTab, setDrawerTab] = useState<"logs" | "terminal">(() => {
    if (typeof window !== "undefined") {
      const sp = new URLSearchParams(window.location.search);
      if (sp.get("tab") === "terminal") {
        return "terminal";
      }
    }
    return "logs";
  });
  const [terminalBranch, setTerminalBranch] = useState<string>("");

  const [compareOpen, setCompareOpen] = useState(false);
  const [repoBranches, setRepoBranches] = useState<BranchInfo[]>([]);
  const [branchesLoading, setBranchesLoading] = useState(false);
  const [branchesError, setBranchesError] = useState<string | null>(null);
  const [selectedCompareBranch, setSelectedCompareBranch] = useState("");
  const [compareActionLoading, setCompareActionLoading] = useState(false);
  const [compareActionError, setCompareActionError] = useState<string | null>(null);

  const seenSeqRef = useRef<Set<number>>(new Set());
  const maxSeqRef = useRef<number>(0);
  const seenDeltaIdsRef = useRef<Set<string>>(new Set());
  const pendingLogsRef = useRef<StreamLogItem[]>([]);
  const logFlushHandleRef = useRef<{ id: number; kind: "raf" | "timeout" } | null>(null);
  const firstWsEventRef = useRef(false);
  const firstLogRef = useRef(false);
  const viewModeRef = useRef<ViewMode>(viewMode);
  const lastWorkspaceViewRef = useRef<ViewMode>("split");

  const flushPendingLogs = useCallback(() => {
    logFlushHandleRef.current = null;
    if (pendingLogsRef.current.length === 0) return;
    const batch = pendingLogsRef.current;
    pendingLogsRef.current = [];
    setLogs((prev) => {
      const merged = prev.concat(batch);
      return merged.length > 3000 ? merged.slice(merged.length - 3000) : merged;
    });
  }, []);

  const enqueueLogItem = useCallback(
    (item: StreamLogItem) => {
      pendingLogsRef.current.push(item);
      if (logFlushHandleRef.current !== null) return;
      if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
        const id = window.requestAnimationFrame(() => {
          flushPendingLogs();
        });
        logFlushHandleRef.current = { id, kind: "raf" };
      } else {
        const id = setTimeout(() => {
          flushPendingLogs();
        }, 16) as unknown as number;
        logFlushHandleRef.current = { id, kind: "timeout" };
      }
    },
    [flushPendingLogs]
  );

  const handleClearLogs = useCallback(() => {
    pendingLogsRef.current = [];
    if (logFlushHandleRef.current !== null) {
      if (
        logFlushHandleRef.current.kind === "raf" &&
        typeof window !== "undefined" &&
        typeof window.cancelAnimationFrame === "function"
      ) {
        window.cancelAnimationFrame(logFlushHandleRef.current.id);
      } else {
        clearTimeout(logFlushHandleRef.current.id);
      }
      logFlushHandleRef.current = null;
    }
    setLogs([]);
  }, []);

  const setLogsSafe = useCallback<typeof setLogs>(
    (updater) => {
      if (Array.isArray(updater) && updater.length === 0) {
        handleClearLogs();
        return;
      }
      setLogs(updater);
    },
    [handleClearLogs]
  );

  useEffect(() => {
    return () => {
      if (logFlushHandleRef.current !== null) {
        if (
          logFlushHandleRef.current.kind === "raf" &&
          typeof window !== "undefined" &&
          typeof window.cancelAnimationFrame === "function"
        ) {
          window.cancelAnimationFrame(logFlushHandleRef.current.id);
        } else {
          clearTimeout(logFlushHandleRef.current.id);
        }
        logFlushHandleRef.current = null;
      }
      pendingLogsRef.current = [];
    };
  }, []);

  useEffect(() => {
    viewModeRef.current = viewMode;
    if (viewMode !== "terminal") {
      lastWorkspaceViewRef.current = viewMode;
    }
  }, [viewMode]);

  const isUploadSession = Boolean(
    session && (session.source_type === "upload" || session.repo_url.startsWith("upload://"))
  );

  const setViewModeSafe = useCallback(
    (nextMode: ViewMode) => {
      if (isUploadSession && (nextMode === "diff" || nextMode === "both")) {
        setViewMode("split");
        return;
      }
      setViewMode(nextMode);
      if (nextMode === "runtime" || nextMode === "split_runtime") {
        setUnreadDivergences(0);
      }
    },
    [isUploadSession]
  );

  const handleOpenTerminal = useCallback((_instanceId: string, branchName: string) => {
    setTerminalBranch(branchName);
    setDrawerTab("terminal");
  }, []);

  const handleToggleTerminalView = useCallback(() => {
    setDrawerTab("logs");
    setViewMode((current) =>
      current === "terminal" ? lastWorkspaceViewRef.current : "terminal"
    );
  }, []);

  const appendDelta = useCallback((delta: RuntimeDeltaEvent, countUnread: boolean) => {
    if (seenDeltaIdsRef.current.has(delta.delta_id)) {
      return;
    }
    seenDeltaIdsRef.current.add(delta.delta_id);
    if (seenDeltaIdsRef.current.size > 1000) {
      const first = seenDeltaIdsRef.current.values().next().value;
      if (typeof first === "string") {
        seenDeltaIdsRef.current.delete(first);
      }
    }
    setDeltas((prev) => {
      const next = [...prev, delta];
      return next.length > 200 ? next.slice(next.length - 200) : next;
    });
    if (
      countUnread &&
      delta.has_divergence &&
      viewModeRef.current !== "runtime" &&
      viewModeRef.current !== "split_runtime"
    ) {
      setUnreadDivergences((n) => n + 1);
    }
  }, []);

  const fetchSession = useCallback(async () => {
    try {
      const res = await apiFetch(`/api/sessions/${sessionId}`);
      const data = await readApiJson<SandboxSession>(res, "Session not found.");
      setSession(data);
      setSessionError(null);
      pollFailuresRef.current = 0;
      setPollWarning(null);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to load session.";
      setSessionError(msg);
      pollFailuresRef.current += 1;
      if (pollFailuresRef.current >= 2) {
        setPollWarning(`Control-plane connection interrupted (${msg}).`);
      }
    }
  }, [sessionId]);

  const fetchDiff = useCallback(
    async (explicitCompare?: string) => {
      if (isUploadSession) return;
      mark("diff-open-start");
      setDiffLoading(true);
      setDiffError(null);
      try {
        const query = explicitCompare
          ? `?compare=${encodeURIComponent(explicitCompare)}`
          : "";
        const res = await apiFetch(`/api/sessions/${sessionId}/diff${query}`);
        const data = await readApiJson<DiffResponse>(res, "Failed to fetch branch diff.");
        setDiffSummary(data);
      } catch (err) {
        setDiffError(err instanceof Error ? err.message : "Failed to load diff.");
      } finally {
        mark("diff-open-end");
        measure("diff-open", "diff-open-start", "diff-open-end");
        setDiffLoading(false);
      }
    },
    [isUploadSession, sessionId]
  );

  const handleEnvelope = useCallback((env: StreamEnvelope) => {
    if (!firstWsEventRef.current) {
      firstWsEventRef.current = true;
      mark("ws-first-event");
      measure("ws-first-event", "workspace-mount");
    }
    if (typeof env.seq === "number" && env.seq > 0) {
      if (seenSeqRef.current.has(env.seq)) {
        return;
      }
      seenSeqRef.current.add(env.seq);
      if (seenSeqRef.current.size > 4000) {
        const first = seenSeqRef.current.values().next().value;
        if (typeof first === "number") {
          seenSeqRef.current.delete(first);
        }
      }
      if (env.seq > maxSeqRef.current) {
        maxSeqRef.current = env.seq;
      }
    }

    if (env.type === "log") {
      if (!firstLogRef.current) {
        firstLogRef.current = true;
        mark("first-log");
        if (typeof window !== "undefined") {
          window.requestAnimationFrame(() => {
            mark("log-render");
            measure("log-render", "first-log");
          });
        }
      }
      const line = typeof env.payload === "string" ? env.payload : JSON.stringify(env.payload);
      const id = `${env.seq ?? ""}-${env.timestamp}-${Math.random().toString(36).slice(2, 7)}`;
      enqueueLogItem({
        id,
        branch: env.branch,
        service: env.service || "system",
        timestamp: env.timestamp,
        line,
      });
    } else if (env.type === "status" && env.payload && typeof env.payload === "object") {
      const p = env.payload as {
        session_status?: SessionAggregateStatus;
        instance_id?: string;
        status?: BranchStatus;
        commit_sha?: string | null;
        container_id?: string | null;
        terminal_available?: boolean;
        network_name?: string;
        preview_url?: string;
        ws_url?: string | null;
        secondary_urls?: Record<string, string>;
        mode?: BuildMode;
        resource_profile?: ResourceProfile;
        detected_stack?: DetectedStack | null;
        security_posture?: SecurityPosture | null;
        expires_at?: string;
        max_expires_at?: string | null;
        extended_count?: number;
        error?: string | null;
        error_code?: string | null;
        diagnostic?: DiagnosticDetail | null;
        timings?: StageTimings | null;
        backing_services?: string[];
        effective_config_source?: string | null;
        auto_heals?: string[];
      };
      setSession((prev) => {
        if (!prev) return prev;
        const nextInstances = prev.instances.map((inst) => {
          if (inst.instance_id !== p.instance_id && inst.branch_name !== env.branch) {
            return inst;
          }
          return {
            ...inst,
            status: p.status ?? inst.status,
            commit_sha: p.commit_sha !== undefined ? p.commit_sha : inst.commit_sha,
            container_id: p.container_id !== undefined ? p.container_id : inst.container_id,
            terminal_available:
              p.terminal_available !== undefined
                ? p.terminal_available
                : inst.terminal_available,
            network_name: p.network_name ?? inst.network_name,
            preview_url: p.preview_url ?? inst.preview_url,
            ws_url: p.ws_url !== undefined ? p.ws_url : inst.ws_url,
            secondary_urls: p.secondary_urls ?? inst.secondary_urls,
            mode: p.mode ?? inst.mode,
            resource_profile: p.resource_profile ?? inst.resource_profile,
            detected_stack:
              p.detected_stack !== undefined ? p.detected_stack : inst.detected_stack,
            security_posture:
              p.security_posture !== undefined ? p.security_posture : inst.security_posture,
            error: p.error !== undefined ? p.error : inst.error,
            error_code: p.error_code !== undefined ? p.error_code : inst.error_code,
            diagnostic: p.diagnostic !== undefined ? p.diagnostic : inst.diagnostic,
            timings: p.timings !== undefined ? p.timings : inst.timings,
            backing_services:
              p.backing_services !== undefined ? p.backing_services : inst.backing_services,
            effective_config_source:
              p.effective_config_source !== undefined
                ? p.effective_config_source
                : inst.effective_config_source,
            auto_heals: p.auto_heals !== undefined ? p.auto_heals : inst.auto_heals,
          };
        });
        return {
          ...prev,
          status: p.session_status ?? prev.status,
          expires_at: p.expires_at ?? prev.expires_at,
          max_expires_at:
            p.max_expires_at !== undefined ? p.max_expires_at : prev.max_expires_at,
          extended_count: p.extended_count ?? prev.extended_count,
          instances: nextInstances,
        };
      });
    } else if (env.type === "timing" && env.payload && typeof env.payload === "object") {
      const p = env.payload as {
        instance_id?: string;
        timings?: StageTimings | null;
      };
      if (!p.timings) return;
      setSession((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          instances: prev.instances.map((inst) => {
            if (inst.instance_id !== p.instance_id && inst.branch_name !== env.branch) {
              return inst;
            }
            return { ...inst, timings: p.timings ?? inst.timings };
          }),
        };
      });
    } else if (
      env.type === "resource_metrics" &&
      env.payload &&
      typeof env.payload === "object"
    ) {
      const p = env.payload as {
        instance_id?: string;
        metrics?: ResourceMetrics;
      };
      if (!p.metrics) return;
      const metrics = p.metrics;
      setSession((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          instances: prev.instances.map((inst) => {
            if (inst.instance_id !== p.instance_id && inst.branch_name !== env.branch) {
              return inst;
            }
            return { ...inst, resource_metrics: metrics };
          }),
        };
      });
    } else if (env.type === "runtime_delta" && env.payload && typeof env.payload === "object") {
      appendDelta(env.payload as RuntimeDeltaEvent, true);
    } else if (env.type === "service_health" && env.payload && typeof env.payload === "object") {
      const p = env.payload as {
        instance_id?: string;
        mode?: BuildMode;
        resource_profile?: ResourceProfile;
        secondary_urls?: Record<string, string>;
        detected_stack?: DetectedStack | null;
        services?: ServiceHealth[] | null;
      };
      setSession((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          instances: prev.instances.map((inst) => {
            if (inst.instance_id !== p.instance_id && inst.branch_name !== env.branch) {
              return inst;
            }
            return {
              ...inst,
              mode: p.mode ?? inst.mode,
              resource_profile: p.resource_profile ?? inst.resource_profile,
              secondary_urls: p.secondary_urls ?? inst.secondary_urls,
              detected_stack:
                p.detected_stack !== undefined ? p.detected_stack : inst.detected_stack,
              services: p.services ?? inst.services,
            };
          }),
        };
      });
    }
  }, [appendDelta, enqueueLogItem]);

  useEffect(() => {
    let active = true;
    void (async () => {
      if (active) {
        await fetchSession();
      }
    })();
    return () => {
      active = false;
    };
  }, [fetchSession]);

  const sessionCompareBranch = session?.compare_branch ?? null;
  useEffect(() => {
    if (!sessionCompareBranch) return;
    let active = true;
    void (async () => {
      if (!active) return;
      setDiffTargetBranch(sessionCompareBranch);
      await fetchDiff(sessionCompareBranch);
      try {
        const res = await apiFetch(`/api/sessions/${sessionId}/deltas`);
        if (active && res.ok) {
          const items = (await res.json()) as RuntimeDeltaEvent[];
          for (const d of items) {
            appendDelta(d, false);
          }
        }
      } catch {
        // Ignore initial delta fetch error
      }
    })();
    return () => {
      active = false;
    };
  }, [sessionId, sessionCompareBranch, fetchDiff, appendDelta]);

  useEffect(() => {
    const client = new BranchBoxStreamClient(sessionId, {
      onStateChange: setWsState,
      onEnvelope: handleEnvelope,
      onAuthError: (reason) => {
        if (reason) setActionError(`Stream disconnected: ${reason}`);
      },
    });
    client.connect();
    return () => client.disconnect();
  }, [sessionId, handleEnvelope]);

  const sessionStatus = session?.status ?? null;
  useEffect(() => {
    if (wsState === "live" || sessionStatus === "stopped") return;
    let cancelled = false;

    const pollLogs = async () => {
      try {
        const res = await apiFetch(
          `/api/sessions/${sessionId}/logs?after_seq=${maxSeqRef.current}`
        );
        if (!res.ok || cancelled) return;
        const data = (await res.json()) as { events?: StreamEnvelope[] };
        for (const env of data.events ?? []) {
          handleEnvelope(env);
        }
      } catch {
        // Handled via pollWarning
      }
    };

    void pollLogs();
    const timer = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") {
        return;
      }
      void pollLogs();
    }, 1000);
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        void pollLogs();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }
    return () => {
      cancelled = true;
      clearInterval(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
  }, [sessionId, wsState, sessionStatus, handleEnvelope]);

  useEffect(() => {
    if (!sessionStatus || sessionStatus === "stopped") return;
    // Poll fast while the preview is coming up, then back off once it is running.
    const ms =
      sessionStatus === "running" ? 8000 : sessionStatus === "initializing" ? 350 : 4000;
    const timer = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") {
        return;
      }
      void fetchSession();
    }, ms);
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        void fetchSession();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }
    return () => {
      clearInterval(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
  }, [sessionStatus, fetchSession]);

  const loadRepoBranches = useCallback(async () => {
    if (!session || isUploadSession || repoBranches.length > 0) return;
    if (!session.repo_url.startsWith("https://")) return;

    setBranchesLoading(true);
    setBranchesError(null);
    try {
      const res = await apiFetch("/api/repos/branches", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo_url: session.repo_url }),
      });
      const parsed = await readApiJson<BranchesResponse>(
        res,
        "Failed to load repository branches."
      );
      setRepoBranches(parsed.branches);
      const candidate = parsed.branches.find(
        (b) => !session.instances.some((inst) => inst.branch_name === b.name)
      );
      if (candidate) {
        setSelectedCompareBranch(candidate.name);
      }
    } catch (err) {
      setBranchesError(err instanceof Error ? err.message : "Failed to fetch branches.");
    } finally {
      setBranchesLoading(false);
    }
  }, [session, isUploadSession, repoBranches.length]);

  const handleToggleCompare = () => {
    if (isUploadSession) return;
    const next = !compareOpen;
    setCompareOpen(next);
    setCompareActionError(null);
    if (next) {
      void loadRepoBranches();
    }
  };

  const handleInspectCodeDiff = async (targetBranch?: string) => {
    if (isUploadSession) return;
    const target = (targetBranch ?? selectedCompareBranch).trim();
    if (!target || !session) return;
    setCompareActionError(null);
    setDiffTargetBranch(target);
    setViewMode("diff");
    setCompareOpen(false);
    await fetchDiff(target);
  };

  const handleLaunchSideBySide = async (targetBranch?: string) => {
    if (isUploadSession) return;
    const target = (targetBranch ?? selectedCompareBranch).trim();
    if (!target || !session) return;
    setCompareActionLoading(true);
    setCompareActionError(null);
    try {
      const res = await apiFetch(`/api/sessions/${sessionId}/compare`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ branch: target }),
      });
      const updated = await readApiJson<SandboxSession>(
        res,
        "Failed to launch comparison branch."
      );
      setSession(updated);
      setDiffTargetBranch(updated.compare_branch || target);
      setViewMode("split");
      setCompareOpen(false);
      void fetchDiff(updated.compare_branch || target);
    } catch (err) {
      setCompareActionError(
        err instanceof Error ? err.message : "Failed to add comparison branch."
      );
    } finally {
      setCompareActionLoading(false);
    }
  };

  const handleRestartBranch = useCallback(
    async (branchSlug: string) => {
      setActionError(null);
      try {
        const res = await apiFetch(`/api/sessions/${sessionId}/branches/${branchSlug}/restart`, {
          method: "POST",
        });
        await readApiJson(res, `Failed to restart '${branchSlug}'.`);
        await fetchSession();
      } catch (err) {
        setActionError(err instanceof Error ? err.message : `Failed to restart '${branchSlug}'.`);
        await fetchSession();
      }
    },
    [sessionId, fetchSession]
  );

  const handleStopSession = async () => {
    setActionError(null);
    setIsStopping(true);
    try {
      const res = await apiFetch(`/api/sessions/${sessionId}`, { method: "DELETE" });
      await readApiJson(res, "Failed to stop session.");
      await fetchSession();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to stop session.");
    } finally {
      setIsStopping(false);
    }
  };

  const handleExitRepo = async () => {
    setIsExiting(true);
    setActionError(null);
    try {
      if (session && session.status !== "stopped") {
        const res = await apiFetch(`/api/sessions/${sessionId}`, { method: "DELETE" });
        if (!res.ok) {
          throw new Error("Could not clean up running sandbox before exiting.");
        }
      }
      router.push("/");
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to clean up session.");
      setIsExiting(false);
    }
  };

  const handleRelaunchRepo = async () => {
    if (!session) return;
    if (isUploadSession) {
      setRelaunchError("Local upload sessions cannot be cloned from Git; drop your folder again to launch a fresh sandbox.");
      return;
    }
    setIsRelaunching(true);
    setRelaunchError(null);
    try {
      const branches = session.instances.map((i) => i.branch_name);
      const res = await apiFetch("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          repo_url: session.repo_url,
          branches: branches.length > 0 ? branches : [session.base_branch],
          manual_config: session.manual_config ?? undefined,
        }),
      });
      const data = await readApiJson<SandboxSession>(res, "Failed to re-launch session.");
      if (data?.session_id) {
        router.push(`/session/${data.session_id}`);
      }
    } catch (err) {
      setRelaunchError(err instanceof Error ? err.message : "Failed to re-launch session.");
    } finally {
      setIsRelaunching(false);
    }
  };

  const handleRetrySession = useCallback(
    async (
      overrides?: SessionOverrides | null,
      branches?: string[] | null,
      manualConfig?: ManualDeployConfig | null
    ): Promise<boolean> => {
      if (!session) return false;
      setIsRetrying(true);
      setRetryError(null);
      setActionError(null);
      try {
        const res = await apiFetch(`/api/sessions/${sessionId}/retry`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            overrides: overrides ?? null,
            manual_config: manualConfig ?? session.manual_config ?? null,
            branches: branches ?? null,
          }),
        });
        const updated = await readApiJson<SandboxSession>(res, "Failed to retry session.");
        setSession(updated);
        return true;
      } catch (err) {
        const msg = err instanceof Error ? err.message : "Failed to retry session.";
        setRetryError(msg);
        return false;
      } finally {
        setIsRetrying(false);
      }
    },
    [session, sessionId]
  );

  const handleManualRefresh = async () => {
    setIsRefreshing(true);
    try {
      await fetchSession();
    } finally {
      setIsRefreshing(false);
    }
  };

  const handleExtendSession = useCallback(async () => {
    setActionError(null);
    try {
      const res = await apiFetch(`/api/sessions/${sessionId}/extend`, { method: "POST" });
      const data = await readApiJson<ExtendSessionResponse>(res, "Failed to extend session TTL.");
      setSession((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          expires_at: data.expires_at,
          max_expires_at: data.max_expires_at,
          extended_count: data.extended_count,
        };
      });
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to extend session TTL.");
    }
  }, [sessionId]);

  const branchNames = useMemo(
    () => session?.instances.map((i) => i.branch_name) ?? [],
    [session?.instances]
  );

  const primaryTerminalInstance = useMemo(() => {
    const instances = session?.instances ?? [];
    return instances.find((i) => i.status === "running") ?? instances[0] ?? null;
  }, [session?.instances]);

  const activeTerminalInstance = useMemo(() => {
    if (!terminalBranch) return primaryTerminalInstance;
    return (
      session?.instances.find((i) => i.branch_name === terminalBranch) ??
      primaryTerminalInstance
    );
  }, [session?.instances, terminalBranch, primaryTerminalInstance]);

  const latestLogsByBranch = useMemo(() => {
    const map: Record<string, string> = {};
    for (let idx = logs.length - 1; idx >= 0; idx -= 1) {
      const entry = logs[idx];
      if (!map[entry.branch] && entry.line) {
        map[entry.branch] = entry.line;
      }
    }
    return map;
  }, [logs]);

  const serviceNames = useMemo(() => {
    const names = new Set<string>();
    for (const inst of session?.instances ?? []) {
      for (const s of inst.detected_stack?.services ?? []) {
        names.add(s.name);
      }
      for (const s of inst.services ?? []) {
        names.add(s.name);
      }
    }
    return Array.from(names);
  }, [session?.instances]);

  const isMultiBranch = (session?.instances.length ?? 0) >= 2;
  const activeCompareRef = diffTargetBranch || session?.compare_branch || null;
  const showCompareTabs = isMultiBranch || activeCompareRef !== null;
  const hasSecondaryApi = Boolean(
    session?.instances.some((inst) => Boolean(inst.secondary_urls?.api))
  );
  const canReplay = Boolean(
    session &&
      session.instances.length >= 2 &&
      session.instances[0].status === "running" &&
      session.instances[1].status === "running"
  );

  const availableCompareBranches = useMemo(() => {
    if (!session) return repoBranches;
    const activeSet = new Set(session.instances.map((i) => i.branch_name));
    return repoBranches.filter((b) => !activeSet.has(b.name));
  }, [repoBranches, session]);

  const activeProjectId = explicitProjectId ?? session?.persistent_project_id ?? null;

  const refreshGitStatus = useCallback(async () => {
    if (!activeProjectId || isUploadSession || session?.status !== "running") {
      return;
    }
    try {
      const statusResp = await getProjectGitStatus(activeProjectId);
      setGitStatus(statusResp);
    } catch {
      // Git status polling is non-fatal
    }
  }, [activeProjectId, isUploadSession, session?.status]);

  useEffect(() => {
    if (!activeProjectId) return;
    let active = true;

    const loadOrWakeProject = async () => {
      try {
        const proj = await getProject(activeProjectId);
        if (!active) return;
        setProject(proj);
        setProjectError(null);

        const needsWake =
          proj.workspace_status === "sleeping" ||
          proj.workspace_status === "stopped" ||
          !proj.active_session_id;

        if (needsWake && !wakeTriggeredRef.current) {
          wakeTriggeredRef.current = true;
          setSessionError(null);
          setIsWakingProject(true);
          const woken = await wakeProject(activeProjectId);
          if (!active) return;
          setProject(woken);
          if (woken.active_session_id && woken.active_session_id !== sessionId) {
            router.replace(
              `/session/${woken.active_session_id}?project=${encodeURIComponent(woken.id)}`
            );
            return;
          }
          await fetchSession();
        } else if (proj.workspace_status === "running") {
          setIsWakingProject(false);
        }
      } catch (err) {
        if (!active) return;
        setIsWakingProject(false);
        setProjectError(err instanceof Error ? err.message : "Failed to load persistent project.");
      }
    };

    void loadOrWakeProject();
    return () => {
      active = false;
    };
  }, [activeProjectId, fetchSession, router, sessionId]);

  const effectiveIsWakingProject =
    isWakingProject &&
    session?.status !== "running" &&
    session?.status !== "failed";

  useEffect(() => {
    if (!activeProjectId || isUploadSession || session?.status !== "running") return;
    let active = true;
    const poll = () => {
      void getProjectGitStatus(activeProjectId)
        .then((statusResp) => {
          if (active) setGitStatus(statusResp);
        })
        .catch(() => {
          // Git status polling is non-fatal
        });
    };
    poll();
    const timer = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") {
        return;
      }
      poll();
    }, 15_000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [activeProjectId, isUploadSession, session?.status]);

  const handleWakeProject = useCallback(async () => {
    if (!activeProjectId) return;
    setIsWakingProject(true);
    setProjectError(null);
    setActionError(null);
    try {
      const woken = await wakeProject(activeProjectId);
      setProject(woken);
      if (woken.active_session_id && woken.active_session_id !== sessionId) {
        router.replace(
          `/session/${woken.active_session_id}?project=${encodeURIComponent(woken.id)}`
        );
        return;
      }
      await fetchSession();
    } catch (err) {
      setIsWakingProject(false);
      const msg = err instanceof Error ? err.message : "Failed to wake workspace.";
      setProjectError(msg);
      setActionError(msg);
    }
  }, [activeProjectId, fetchSession, router, sessionId]);

  const handleSleepProject = useCallback(async () => {
    if (!activeProjectId) return;
    setIsPuttingToSleep(true);
    setActionError(null);
    try {
      const slept = await sleepProject(activeProjectId);
      setProject(slept);
      await fetchSession();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to put workspace to sleep.");
    } finally {
      setIsPuttingToSleep(false);
    }
  }, [activeProjectId, fetchSession]);

  const handleSaveAsPersistentProject = useCallback(async () => {
    if (!session || isUploadSession || activeProjectId) return;
    setIsSavingPersistentProject(true);
    setActionError(null);
    try {
      const created = await createGitProject({
        repoUrl: session.repo_url,
        name: session.repo_name,
        branch: session.instances[0]?.branch_name || session.base_branch,
        autoStart: true,
      });
      setProject(created);
      if (created.active_session_id) {
        router.push(
          `/session/${created.active_session_id}?project=${encodeURIComponent(created.id)}`
        );
      }
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to save as persistent project."
      );
    } finally {
      setIsSavingPersistentProject(false);
    }
  }, [activeProjectId, isUploadSession, router, session]);

  return {
    session,
    sessionError,
    actionError,
    setActionError,
    pollWarning,
    activeProjectId,
    project,
    setProject,
    isWakingProject: effectiveIsWakingProject,
    projectError,
    gitStatus,
    isPuttingToSleep,
    isSavingPersistentProject,
    refreshGitStatus,
    handleWakeProject,
    handleSleepProject,
    handleSaveAsPersistentProject,
    viewMode,
    setViewMode: setViewModeSafe,
    diffSummary,
    diffLoading,
    diffError,
    diffTargetBranch,
    deltas,
    setDeltas,
    unreadDivergences,
    logs,
    setLogs: setLogsSafe,
    clearLogs: handleClearLogs,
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
  };
}
