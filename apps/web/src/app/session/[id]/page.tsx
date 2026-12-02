"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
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
  Square,
  Terminal,
  X,
} from "lucide-react";
import { CodeDiffViewer } from "../../../components/CodeDiffViewer";
import {
  MultiBranchLogDrawer,
  StreamLogItem,
} from "../../../components/MultiBranchLogDrawer";
import { RepoForm } from "../../../components/RepoForm";
import { ResizableSplit } from "../../../components/ResizableSplit";
import { RuntimeDiffPanel } from "../../../components/RuntimeDiffPanel";
import { SecurityGovernanceBar } from "../../../components/SecurityGovernanceBar";
import { ShareSnapshotButton } from "../../../components/ShareSnapshotButton";
import { SplitPreviewWorkspace } from "../../../components/SplitPreviewWorkspace";
import { TerminalPane } from "../../../components/TerminalPane";
import {
  BranchInfo,
  BranchesResponse,
  BranchStatus,
  BuildMode,
  DetectedStack,
  DiffResponse,
  ExtendSessionResponse,
  ResourceMetrics,
  ResourceProfile,
  RuntimeDeltaEvent,
  SandboxSession,
  SecurityPosture,
  ServiceHealth,
  SessionAggregateStatus,
  StreamEnvelope,
  getApiHttpBase,
  readApiJson,
  statusBadgeStyle,
} from "../../../components/types";
import { BranchBoxStreamClient, WsConnectionState } from "../../../lib/ws-client";

type ViewMode = "split" | "diff" | "runtime" | "split_runtime" | "both" | "terminal";

export default function SessionWorkspacePage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const sessionId = params.id;

  const [session, setSession] = useState<SandboxSession | null>(null);
  const [sessionError, setSessionError] = useState<string | null>(null);
  const [pollWarning, setPollWarning] = useState<string | null>(null);
  const pollFailuresRef = useRef(0);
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
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [newRepoOpen, setNewRepoOpen] = useState(false);
  const [stopCurrentOnNewRepo, setStopCurrentOnNewRepo] = useState(false);
  const [copiedRepo, setCopiedRepo] = useState(false);
  const [drawerTab, setDrawerTab] = useState<"logs" | "terminal">("logs");
  const [terminalBranch, setTerminalBranch] = useState<string>("");

  useEffect(() => {
    if (typeof window === "undefined") return;
    const sp = new URLSearchParams(window.location.search);
    if (sp.get("tab") === "terminal") {
      setDrawerTab("terminal");
    }
  }, []);

  useEffect(() => {
    if (!newRepoOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNewRepoOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [newRepoOpen]);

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

  // Optional Compare drawer state (for single-branch sessions)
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
  const viewModeRef = useRef<ViewMode>(viewMode);
  viewModeRef.current = viewMode;
  const lastWorkspaceViewRef = useRef<ViewMode>("split");
  if (viewMode !== "terminal") {
    lastWorkspaceViewRef.current = viewMode;
  }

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
      const res = await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}`, {
        cache: "no-store",
      });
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
        setPollWarning(
          `Lost connection to the BranchBox web proxy (${msg}). If the server restarted or changed ports, reload this session on the active URL.`
        );
      }
    }
  }, [sessionId]);

  const fetchDiff = useCallback(
    async (explicitCompare?: string) => {
      setDiffLoading(true);
      setDiffError(null);
      try {
        const query = explicitCompare
          ? `?compare=${encodeURIComponent(explicitCompare)}`
          : "";
        const res = await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/diff${query}`, {
          cache: "no-store",
        });
        const data = await readApiJson<DiffResponse>(res, "Failed to fetch branch diff.");
        setDiffSummary(data);
      } catch (err) {
        setDiffError(err instanceof Error ? err.message : "Failed to load diff.");
      } finally {
        setDiffLoading(false);
      }
    },
    [sessionId]
  );

  const handleEnvelope = useCallback((env: StreamEnvelope) => {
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
      const line = typeof env.payload === "string" ? env.payload : JSON.stringify(env.payload);
      const id = `${env.seq ?? ""}-${env.timestamp}-${Math.random().toString(36).slice(2, 7)}`;
      setLogs((prev) => {
        const next = [
          ...prev,
          {
            id,
            branch: env.branch,
            service: env.service || "system",
            timestamp: env.timestamp,
            line,
          },
        ];
        return next.length > 2000 ? next.slice(next.length - 2000) : next;
      });
    } else if (env.type === "status" && env.payload && typeof env.payload === "object") {
      const p = env.payload as {
        session_status?: SessionAggregateStatus;
        instance_id?: string;
        status?: BranchStatus;
        commit_sha?: string | null;
        container_id?: string | null;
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
            return {
              ...inst,
              resource_metrics: metrics,
            };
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
  }, [appendDelta]);

  useEffect(() => {
    void fetchSession();
  }, [fetchSession]);

  // Fetch diff and stored runtime deltas when session is comparing 2+ branches
  const sessionCompareBranch = session?.compare_branch ?? null;
  useEffect(() => {
    if (sessionCompareBranch) {
      setDiffTargetBranch(sessionCompareBranch);
      void fetchDiff(sessionCompareBranch);
      fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/deltas`, { cache: "no-store" })
        .then((res) => (res.ok ? res.json() : []))
        .then((items: RuntimeDeltaEvent[]) => {
          for (const d of items) {
            appendDelta(d, false);
          }
        })
        .catch(() => {});
    }
  }, [sessionId, sessionCompareBranch, fetchDiff, appendDelta]);

  useEffect(() => {
    if (viewMode === "runtime" || viewMode === "split_runtime") {
      setUnreadDivergences(0);
    }
  }, [viewMode]);

  // Connect multiplexed WebSocket stream
  useEffect(() => {
    const client = new BranchBoxStreamClient(sessionId, {
      onStateChange: setWsState,
      onEnvelope: handleEnvelope,
    });

    client.connect();
    return () => client.disconnect();
  }, [sessionId, handleEnvelope]);

  // Same-origin HTTP fallback for logs when WebSocket is not live
  const sessionStatus = session?.status ?? null;
  useEffect(() => {
    if (wsState === "live" || sessionStatus === "stopped") return;
    let cancelled = false;

    const pollLogs = async () => {
      try {
        const res = await fetch(
          `${getApiHttpBase()}/api/sessions/${sessionId}/logs?after_seq=${maxSeqRef.current}`,
          { cache: "no-store" }
        );
        if (!res.ok || cancelled) return;
        const data = (await res.json()) as { events?: StreamEnvelope[] };
        for (const env of data.events ?? []) {
          handleEnvelope(env);
        }
      } catch {
        // Ignore transient poll errors
      }
    };

    void pollLogs();
    const timer = setInterval(() => {
      void pollLogs();
    }, 1000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [sessionId, wsState, sessionStatus, handleEnvelope]);

  // Lightweight backup poll while any branch is active
  useEffect(() => {
    if (!sessionStatus || sessionStatus === "stopped") return;
    const ms = sessionStatus === "running" ? 8000 : 1200;
    const timer = setInterval(() => {
      void fetchSession();
    }, ms);
    return () => clearInterval(timer);
  }, [sessionStatus, fetchSession]);

  const loadRepoBranches = useCallback(async () => {
    if (!session || repoBranches.length > 0) return;
    if (!session.repo_url.startsWith("https://")) return;

    setBranchesLoading(true);
    setBranchesError(null);
    try {
      const res = await fetch(`${getApiHttpBase()}/api/repos/branches`, {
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
  }, [session, repoBranches.length]);

  const handleToggleCompare = () => {
    const next = !compareOpen;
    setCompareOpen(next);
    setCompareActionError(null);
    if (next) {
      void loadRepoBranches();
    }
  };

  const handleInspectCodeDiff = async (targetBranch?: string) => {
    const target = (targetBranch ?? selectedCompareBranch).trim();
    if (!target || !session) return;
    setCompareActionError(null);
    setDiffTargetBranch(target);
    setViewMode("diff");
    setCompareOpen(false);
    await fetchDiff(target);
  };

  const handleLaunchSideBySide = async (targetBranch?: string) => {
    const target = (targetBranch ?? selectedCompareBranch).trim();
    if (!target || !session) return;
    setCompareActionLoading(true);
    setCompareActionError(null);
    try {
      const res = await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/compare`, {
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
      await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/branches/${branchSlug}/restart`, {
        method: "POST",
      });
      await fetchSession();
    },
    [sessionId, fetchSession]
  );

  const handleStopSession = async () => {
    setIsStopping(true);
    try {
      await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}`, {
        method: "DELETE",
      });
      await fetchSession();
    } finally {
      setIsStopping(false);
    }
  };

  const handleExitRepo = async () => {
    setIsExiting(true);
    try {
      if (session && session.status !== "stopped") {
        await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}`, {
          method: "DELETE",
        });
      }
      router.push("/");
    } finally {
      setIsExiting(false);
    }
  };

  const handleRelaunchRepo = async () => {
    if (!session) return;
    setIsRelaunching(true);
    setRelaunchError(null);
    try {
      const branches = session.instances.map((i) => i.branch_name);
      const res = await fetch(`${getApiHttpBase()}/api/sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          repo_url: session.repo_url,
          branches: branches.length > 0 ? branches : [session.base_branch],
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

  const handleManualRefresh = async () => {
    setIsRefreshing(true);
    try {
      await fetchSession();
    } finally {
      setIsRefreshing(false);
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

  const handleExtendSession = useCallback(async () => {
    const res = await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/extend`, {
      method: "POST",
    });
    if (!res.ok) return;
    const data = (await res.json()) as ExtendSessionResponse;
    setSession((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        expires_at: data.expires_at,
        max_expires_at: data.max_expires_at,
        extended_count: data.extended_count,
      };
    });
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
      {/* Workspace Header Bar */}
      <header className="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1.5 sm:px-4">
        <div className="flex min-w-0 items-center gap-2">
          <Link
            href="/"
            title="Return to BranchBox Home"
            className="flex items-center gap-1.5 text-sm font-semibold tracking-tight text-[#18181B] hover:text-[#0891B2]"
          >
            <svg width="18" height="18" viewBox="0 0 20 20" fill="none" aria-hidden="true">
              <line
                x1="6"
                y1="5.5"
                x2="6"
                y2="14.5"
                stroke="#18181B"
                strokeWidth="1.6"
                strokeLinecap="round"
              />
              <path
                d="M6 12C6 9.5 14 10 14 7.5"
                stroke="#0891B2"
                strokeWidth="1.6"
                strokeLinecap="round"
              />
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
                    <span className="truncate">
                      {session.owner}/{session.repo_name}
                    </span>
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
                  {copiedRepo ? (
                    <Check className="h-3 w-3 text-[#10B981]" />
                  ) : (
                    <Copy className="h-3 w-3" />
                  )}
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
              <span
                className={`rounded border px-2 py-0.5 font-mono text-[10px] font-medium uppercase ${statusBadgeStyle(
                  session.status
                )}`}
              >
                {session.status}
              </span>
            </>
          )}
        </div>

        {/* Workspace Actions: View Switcher + Terminal + Compare + New Repo + Stop + Exit */}
        <div className="flex flex-wrap items-center gap-1.5">
          {showCompareTabs && (
            <div className="inline-flex items-center rounded-md border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
              <button
                type="button"
                onClick={() => setViewMode("split")}
                className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                  viewMode === "split"
                    ? "bg-[#FFFFFF] text-[#0891B2]"
                    : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <Columns2 className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">
                  {isMultiBranch ? "Live Split" : "Preview"}
                </span>
              </button>
              <button
                type="button"
                onClick={() => setViewMode("diff")}
                className={`inline-flex items-center gap-1.5 rounded px-2 py-1 text-[11px] font-medium transition-colors ${
                  viewMode === "diff"
                    ? "bg-[#FFFFFF] text-[#0891B2]"
                    : "text-[#52525B] hover:text-[#18181B]"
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
                      viewMode === "runtime"
                        ? "bg-[#FFFFFF] text-[#0891B2]"
                        : "text-[#52525B] hover:text-[#18181B]"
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
                      viewMode === "split_runtime"
                        ? "bg-[#FFFFFF] text-[#0891B2]"
                        : "text-[#52525B] hover:text-[#18181B]"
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
                    viewMode === "both"
                      ? "bg-[#FFFFFF] text-[#0891B2]"
                      : "text-[#52525B] hover:text-[#18181B]"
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
              title={
                viewMode === "terminal"
                  ? "Return to workspace"
                  : "Open full-screen interactive Linux terminal"
              }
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
              <span className="hidden sm:inline">
                {activeCompareRef ? "Change Compare" : "Compare"}
              </span>
            </button>
          )}

          {session && !isMultiBranch && activeCompareRef && session.status !== "stopped" && (
            <button
              type="button"
              disabled={compareActionLoading}
              onClick={() => void handleLaunchSideBySide(activeCompareRef)}
              title={`Launch ${activeCompareRef} in a side-by-side live container`}
              className="hidden h-8 items-center gap-1.5 rounded border border-[#0891B2]/40 bg-[#0891B2]/10 px-2.5 text-xs font-medium text-[#0891B2] transition-colors hover:bg-[#0891B2] hover:text-[#FFFFFF] disabled:opacity-50 lg:inline-flex"
            >
              <Play className="h-3 w-3" />
              <span>
                {compareActionLoading ? "Launching..." : `Run ${activeCompareRef} Live`}
              </span>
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
            title="Launch a new GitHub repository"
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
              title="Stop sandbox containers while keeping logs visible"
              className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-xs font-medium text-[#B91C1C] transition-colors hover:border-[#DC2626] hover:bg-[#FEF2F2] disabled:cursor-not-allowed disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
            >
              <Square className="h-3 w-3" />
              <span className="hidden sm:inline">{isStopping ? "Stopping..." : "Stop"}</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => void handleExitRepo()}
            disabled={isExiting || isStopping}
            title={
              session && session.status !== "stopped"
                ? "Stop & destroy this repo sandbox and return Home"
                : "Exit this repo and return Home"
            }
            className="inline-flex h-8 items-center gap-1.5 rounded border border-[#DC2626]/40 bg-[#FEF2F2] px-2.5 text-xs font-medium text-[#B91C1C] transition-colors hover:border-[#DC2626] hover:bg-[#FEE2E2] disabled:cursor-not-allowed disabled:opacity-50"
          >
            <LogOut className="h-3.5 w-3.5" />
            <span>{isExiting ? "Exiting..." : "Exit Repo"}</span>
          </button>
        </div>
      </header>

      {/* Phase 5 Security Governance & Idle TTL Bar */}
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

      {/* Quick recovery bar when session is stopped or failed */}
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
              onClick={() => void handleRelaunchRepo()}
              disabled={isRelaunching}
              className="inline-flex h-7 items-center gap-1.5 rounded bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:opacity-50"
            >
              <RotateCcw className={`h-3 w-3 ${isRelaunching ? "animate-spin" : ""}`} />
              <span>{isRelaunching ? "Relaunching..." : "Relaunch Repo"}</span>
            </button>
            <button
              type="button"
              onClick={() => setNewRepoOpen(true)}
              className="inline-flex h-7 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
            >
              <FolderPlus className="h-3 w-3 text-[#0891B2]" />
              <span>New Repo</span>
            </button>
            <Link
              href="/"
              className="inline-flex h-7 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
            >
              <Home className="h-3 w-3" />
              <span>Home</span>
            </Link>
          </div>
        </div>
      )}

      {/* Connection warning if polling fails repeatedly while a session is open */}
      {session && pollWarning && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#F59E0B]/40 bg-[#FEF3C7] px-3 py-1.5 text-[11px] text-[#92400E]">
          <span className="inline-flex items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-[#D97706]" />
            <span>{pollWarning}</span>
          </span>
          <button
            type="button"
            onClick={() => void fetchSession()}
            className="inline-flex items-center gap-1 rounded border border-[#D97706]/40 bg-[#FFFFFF] px-2 py-0.5 font-medium text-[#92400E] hover:bg-[#FFFBEB]"
          >
            <RefreshCw className="h-3 w-3" />
            Retry
          </button>
        </div>
      )}

      {/* Expandable Optional Compare Feature Bar */}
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
                className="h-8 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none"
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
                aria-label="Branch name to compare"
                className="h-8 w-48 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none"
              />
            )}

            <button
              type="button"
              disabled={!selectedCompareBranch.trim() || compareActionLoading}
              onClick={() => void handleInspectCodeDiff()}
              className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 text-xs font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:cursor-not-allowed disabled:opacity-50"
            >
              <FileDiff className="h-3.5 w-3.5 text-[#0891B2]" />
              View Code Diff
            </button>

            <button
              type="button"
              disabled={!selectedCompareBranch.trim() || compareActionLoading}
              onClick={() => void handleLaunchSideBySide()}
              className="inline-flex h-8 items-center gap-1.5 rounded bg-[#0891B2] px-3 text-xs font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:cursor-not-allowed disabled:bg-[#E4E4E7] disabled:text-[#52525B]"
            >
              <Columns2 className="h-3.5 w-3.5" />
              {compareActionLoading ? "Launching..." : "Run Live Side-by-Side"}
            </button>
          </div>

          <div className="flex items-center gap-2">
            {(branchesError || compareActionError) && (
              <span className="text-[11px] text-[#B91C1C]">
                {compareActionError || branchesError}
              </span>
            )}
            <button
              type="button"
              onClick={() => setCompareOpen(false)}
              title="Close compare bar"
              className="rounded p-1 text-[#52525B] hover:bg-[#E4E4E7] hover:text-[#18181B]"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* Main Workspace Content */}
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
          />
        ) : viewMode === "terminal" ? (
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[#FFFFFF]">
            {session.instances.length > 1 && (
              <div className="flex flex-wrap items-center gap-1.5 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1.5">
                <span className="font-mono text-[10px] uppercase text-[#52525B]">
                  Sandbox Branch:
                </span>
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

        {/* Log & Shell Drawer (hidden in full-screen terminal view) */}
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

      {/* New Repo Modal */}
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
                className="rounded p-1 text-[#52525B] transition-colors hover:bg-[#E4E4E7] hover:text-[#18181B]"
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
                        await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}`, {
                          method: "DELETE",
                        });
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
                    className="h-3.5 w-3.5 rounded border-[#D4D4D8] text-[#0891B2] focus:ring-[#0891B2]"
                  />
                  <span>
                    Stop current sandbox (
                    <code className="font-mono text-[11px]">
                      {session.owner}/{session.repo_name}
                    </code>
                    ) when launching
                  </span>
                </label>
              )}
            </div>

            <div className="flex items-center justify-between border-t border-[#E4E4E7] bg-[#F4F4F5]/60 px-5 py-2.5 text-xs">
              <Link
                href="/"
                onClick={() => setNewRepoOpen(false)}
                className="inline-flex items-center gap-1.5 font-medium text-[#52525B] hover:text-[#0891B2]"
              >
                <Home className="h-3.5 w-3.5" />
                <span>View all sandboxes on Home</span>
              </Link>
              <button
                type="button"
                onClick={() => setNewRepoOpen(false)}
                className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1 font-medium text-[#18181B] hover:bg-[#F4F4F5]"
              >
                Cancel
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
