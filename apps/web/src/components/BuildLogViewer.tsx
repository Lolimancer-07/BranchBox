"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import { requestWsToken } from "../lib/auth-client";
import { copyTextToClipboard } from "../lib/clipboard";
import { useVirtualLogWindow } from "../lib/log-window";
import {
  BuildMode,
  DetectedStack,
  LogEntry,
  ResourceProfile,
  ServiceHealth,
  SessionData,
  SessionStatus,
  getApiWsBase,
  statusBadgeStyle,
} from "./types";

interface BuildLogViewerProps {
  session: SessionData | null;
  serviceNames: string[];
  onStatusUpdate: (update: {
    status: SessionStatus;
    commit_sha?: string | null;
    container_id?: string | null;
    error?: string | null;
    mode?: BuildMode;
    resource_profile?: ResourceProfile;
    secondary_urls?: Record<string, string>;
  }) => void;
  onServicesUpdate: (update: {
    mode?: BuildMode;
    resource_profile?: ResourceProfile;
    secondary_urls?: Record<string, string>;
    detected_stack?: DetectedStack | null;
    services?: ServiceHealth[] | null;
  }) => void;
}

const SERVICE_PREFIX_RE = /^\[([a-z0-9_-]+)\]\s*/i;

export function BuildLogViewer({
  session,
  serviceNames,
  onStatusUpdate,
  onServicesUpdate,
}: BuildLogViewerProps) {
  const [isCollapsed, setIsCollapsed] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const [selectedService, setSelectedService] = useState<string>("all");
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [wsState, setWsState] = useState<"idle" | "connecting" | "live" | "closed">("idle");
  const [copiedCount, setCopiedCount] = useState<number | null>(null);
  const copiedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const seenSeqRef = useRef<Set<number>>(new Set());
  const scrollContainerRef = useRef<HTMLDivElement | null>(null);
  const onStatusUpdateRef = useRef(onStatusUpdate);
  const onServicesUpdateRef = useRef(onServicesUpdate);
  useEffect(() => {
    return () => {
      if (copiedTimerRef.current) {
        clearTimeout(copiedTimerRef.current);
      }
    };
  }, []);
  useEffect(() => {
    onStatusUpdateRef.current = onStatusUpdate;
    onServicesUpdateRef.current = onServicesUpdate;
  }, [onStatusUpdate, onServicesUpdate]);

  const sessionId = session?.session_id ?? null;

  useEffect(() => {
    seenSeqRef.current = new Set();

    if (!sessionId) {
      return;
    }

    let closedByEffect = false;
    let socket: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let pendingLogs: LogEntry[] = [];
    let flushRafId: number | null = null;
    let flushTimerId: ReturnType<typeof setTimeout> | null = null;

    const flushPending = () => {
      flushRafId = null;
      flushTimerId = null;
      if (closedByEffect || pendingLogs.length === 0) return;
      const batch = pendingLogs;
      pendingLogs = [];
      setLogs((prev) => {
        const merged = prev.concat(batch);
        return merged.length > 3000 ? merged.slice(merged.length - 3000) : merged;
      });
    };

    const enqueueLog = (entry: LogEntry) => {
      pendingLogs.push(entry);
      if (flushRafId !== null || flushTimerId !== null) return;
      if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
        flushRafId = window.requestAnimationFrame(flushPending);
      } else {
        flushTimerId = setTimeout(flushPending, 16);
      }
    };

    const connect = async () => {
      if (closedByEffect) return;
      setLogs((prev) => (prev.length === 0 ? prev : []));
      setWsState("connecting");
      const token = await requestWsToken(sessionId, ["stream"]);
      if (closedByEffect) return;
      const params = new URLSearchParams({ after_seq: "0" });
      if (token) params.set("token", token);
      const url = `${getApiWsBase()}/ws/sessions/${sessionId}/logs?${params.toString()}`;
      socket = new WebSocket(url);

      socket.onopen = () => {
        if (!closedByEffect) {
          setWsState("live");
        }
      };

      socket.onmessage = (event) => {
        if (closedByEffect || typeof event.data !== "string") return;
        try {
          const payload = JSON.parse(event.data);
          if (payload.type === "log") {
            const seq = Number(payload.seq ?? 0);
            if (seq > 0 && seenSeqRef.current.has(seq)) {
              return;
            }
            if (seq > 0) {
              seenSeqRef.current.add(seq);
            }
            enqueueLog(payload as LogEntry);
          } else if (payload.type === "status" && payload.status) {
            onStatusUpdateRef.current({
              status: payload.status as SessionStatus,
              commit_sha: payload.commit_sha ?? undefined,
              container_id: payload.container_id ?? undefined,
              error: payload.error ?? undefined,
              mode: payload.mode ?? undefined,
              resource_profile: payload.resource_profile ?? undefined,
              secondary_urls: payload.secondary_urls ?? undefined,
            });
          } else if (payload.type === "services") {
            onServicesUpdateRef.current({
              mode: payload.mode ?? undefined,
              resource_profile: payload.resource_profile ?? undefined,
              secondary_urls: payload.secondary_urls ?? undefined,
              detected_stack: payload.detected_stack ?? undefined,
              services: payload.services ?? undefined,
            });
          }
        } catch {
          // Ignore malformed frames
        }
      };

      socket.onclose = () => {
        if (closedByEffect) return;
        setWsState("closed");
        reconnectTimer = setTimeout(() => {
          void connect();
        }, 2000);
      };

      socket.onerror = () => {
        socket?.close();
      };
    };

    void connect();

    return () => {
      closedByEffect = true;
      pendingLogs = [];
      if (
        flushRafId !== null &&
        typeof window !== "undefined" &&
        typeof window.cancelAnimationFrame === "function"
      ) {
        window.cancelAnimationFrame(flushRafId);
      }
      if (flushTimerId !== null) {
        clearTimeout(flushTimerId);
      }
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
      }
      if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
        socket.close();
      }
    };
  }, [sessionId]);

  const filterChips = useMemo(() => {
    const unique = new Set<string>(serviceNames);
    return Array.from(unique);
  }, [serviceNames]);

  const activeService =
    selectedService === "all" || filterChips.includes(selectedService)
      ? selectedService
      : "all";

  const filteredLogs = useMemo(() => {
    if (activeService === "all") {
      return logs;
    }
    const target = activeService.toLowerCase();
    return logs.filter((entry) => {
      const match = entry.line.match(SERVICE_PREFIX_RE);
      return match !== null && match[1].toLowerCase() === target;
    });
  }, [logs, activeService]);

  const { windowSlice, handleScroll } = useVirtualLogWindow(
    scrollContainerRef,
    filteredLogs.length,
    autoScroll,
    !isCollapsed
  );

  const visibleLogs = useMemo(
    () => filteredLogs.slice(windowSlice.startIdx, windowSlice.endIdx),
    [filteredLogs, windowSlice.startIdx, windowSlice.endIdx]
  );

  useEffect(() => {
    if (!autoScroll || isCollapsed || !scrollContainerRef.current) return;
    scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight;
  }, [filteredLogs.length, autoScroll, isCollapsed]);

  const formatTime = (iso: string) => {
    try {
      return new Date(iso).toLocaleTimeString([], {
        hour12: false,
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch {
      return "--:--:--";
    }
  };

  if (isCollapsed) {
    return (
      <aside className="flex shrink-0 items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-2 lg:w-12 lg:flex-col lg:border-b-0 lg:border-r lg:py-3">
        <button
          type="button"
          onClick={() => setIsCollapsed(false)}
          title="Expand build & runtime log drawer"
          className="inline-flex items-center gap-2 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-1 text-xs font-medium text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2] lg:flex-col lg:px-1.5 lg:py-2"
        >
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path
              d="M3 4l4 4-4 4M8.5 12H13"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span className="lg:hidden">Logs ({filteredLogs.length})</span>
        </button>

        {session && (
          <span
            className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase lg:hidden ${statusBadgeStyle(
              session.status
            )}`}
          >
            {session.status}
          </span>
        )}
      </aside>
    );
  }

  return (
    <aside className="flex h-72 shrink-0 flex-col border-b border-[#E4E4E7] bg-[#FFFFFF] lg:h-auto lg:w-[440px] lg:border-b-0 lg:border-r xl:w-[480px]">
      <div className="flex items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-2">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setIsCollapsed(true)}
            title="Collapse log drawer"
            className="inline-flex h-6 w-6 items-center justify-center rounded border border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
          >
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path
                d="M10 4L6 8l4 4"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </button>
          <span className="text-xs font-semibold tracking-tight text-[#18181B]">
            Build &amp; Runtime Logs
          </span>
          <span className="rounded bg-[#E4E4E7] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]">
            {filteredLogs.length}
          </span>
        </div>

        <div className="flex items-center gap-2">
          {session && (
            <span
              className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase ${statusBadgeStyle(
                session.status
              )}`}
            >
              {session.status}
            </span>
          )}

          <span className="inline-flex items-center gap-1 font-mono text-[10px] text-[#52525B]">
            <span
              className={`h-1.5 w-1.5 rounded-full ${
                wsState === "live"
                  ? "bg-[#0891B2]"
                  : wsState === "connecting"
                  ? "bg-[#52525B]"
                  : "bg-[#E4E4E7]"
              }`}
            />
            {wsState === "live" ? "WS" : wsState}
          </span>

          <button
            type="button"
            onClick={() => setAutoScroll((v) => !v)}
            className={`rounded border px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
              autoScroll
                ? "border-[#0891B2]/50 bg-[#0891B2]/10 text-[#0891B2]"
                : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B]"
            }`}
          >
            {autoScroll ? "Auto" : "Paused"}
          </button>

          <button
            type="button"
            disabled={filteredLogs.length === 0}
            aria-label="Copy all build logs"
            title={
              filteredLogs.length > 0
                ? `Copy all ${filteredLogs.length} log lines`
                : "No logs to copy"
            }
            onClick={() => {
              if (filteredLogs.length === 0) return;
              const text = filteredLogs
                .map((entry) => `${formatTime(entry.timestamp)} ${entry.line}`)
                .join("\n");
              void copyTextToClipboard(text).then((ok) => {
                if (!ok) return;
                setCopiedCount(filteredLogs.length);
                if (copiedTimerRef.current) clearTimeout(copiedTimerRef.current);
                copiedTimerRef.current = setTimeout(() => {
                  setCopiedCount(null);
                  copiedTimerRef.current = null;
                }, 1500);
              });
            }}
            className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B] transition-colors hover:border-[#CBD5E1] hover:text-[#18181B] disabled:cursor-not-allowed disabled:opacity-50"
          >
            {copiedCount !== null ? (
              <Check className="h-3 w-3 text-[#22C55E]" />
            ) : (
              <Copy className="h-3 w-3" />
            )}
            <span>{copiedCount !== null ? `Copied ${copiedCount}` : "Copy"}</span>
          </button>
        </div>
      </div>

      {session && filterChips.length > 0 && (
        <div className="flex flex-wrap items-center gap-1 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1.5">
          <button
            type="button"
            onClick={() => setSelectedService("all")}
            className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
              selectedService === "all"
                ? "border-[#0891B2] bg-[#0891B2] text-[#FFFFFF]"
                : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:border-[#52525B]/40 hover:text-[#18181B]"
            }`}
          >
            All
          </button>
          {filterChips.map((name) => {
            const active = selectedService === name;
            return (
              <button
                key={name}
                type="button"
                onClick={() => setSelectedService(name)}
                className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                  active
                    ? "border-[#0891B2] bg-[#0891B2] text-[#FFFFFF]"
                    : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:border-[#0891B2]/50 hover:text-[#18181B]"
                }`}
              >
                [{name}]
              </button>
            );
          })}
        </div>
      )}

      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto bg-[#FFFFFF] p-3 font-mono text-[11.5px] leading-relaxed text-[#18181B]"
      >
        {!session ? (
          <div className="flex h-full items-center justify-center text-center text-xs text-[#52525B]">
            Launch a branch to stream live git, Nixpacks/polyglot build, and supervisor logs.
          </div>
        ) : filteredLogs.length === 0 ? (
          <div className="flex h-full items-center justify-center text-xs text-[#52525B]">
            {logs.length === 0 ? (
              <>
                Waiting for log stream from session{" "}
                <span className="ml-1 font-semibold">{session.session_id}</span>...
              </>
            ) : (
              <>No log lines matching [{selectedService}] yet.</>
            )}
          </div>
        ) : (
          <div
            className="space-y-0.5"
            style={
              windowSlice.virtualized
                ? {
                    paddingTop: windowSlice.topSpacerPx,
                    paddingBottom: windowSlice.bottomSpacerPx,
                  }
                : undefined
            }
          >
            {visibleLogs.map((entry) => {
              const isSystem = entry.stream === "system";
              const isRuntime = entry.stream === "runtime";
              const isErrorLine =
                entry.line.includes("ERROR:") || entry.status === "failed";

              return (
                <div
                  key={`${entry.seq}-${entry.timestamp}`}
                  className="flex items-start gap-2 rounded px-1 py-0.5 hover:bg-[#F4F4F5]"
                >
                  <span className="shrink-0 select-none text-[10px] text-[#52525B]/70">
                    {formatTime(entry.timestamp)}
                  </span>
                  <span
                    className={`shrink-0 select-none rounded px-1 text-[10px] font-medium ${
                      isSystem
                        ? "bg-[#0891B2]/10 text-[#0891B2]"
                        : isRuntime
                        ? "bg-[#F4F4F5] text-[#18181B]"
                        : "bg-[#F4F4F5] text-[#52525B]"
                    }`}
                  >
                    {entry.stream}
                  </span>
                  <span
                    className={`min-w-0 whitespace-pre-wrap break-all ${
                      isErrorLine
                        ? "font-medium text-[#B91C1C]"
                        : isSystem
                        ? "text-[#0891B2]"
                        : "text-[#18181B]"
                    }`}
                  >
                    {entry.line}
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </aside>
  );
}
