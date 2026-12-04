"use client";

import dynamic from "next/dynamic";
import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronUp, Terminal, Trash2, Maximize2, Minimize2 } from "lucide-react";
import { useVirtualLogWindow } from "../lib/log-window";
import { WsConnectionState } from "../lib/ws-client";
import { BranchInstance } from "./types";

const TerminalPane = dynamic(
  () => import("./TerminalPane").then((mod) => mod.TerminalPane),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-full items-center justify-center p-6 text-xs text-[#52525B]">
        Loading terminal…
      </div>
    ),
  }
);

export interface StreamLogItem {
  id: string;
  branch: string;
  service: string;
  timestamp: string;
  line: string;
}

interface MultiBranchLogDrawerProps {
  branches: string[];
  serviceNames: string[];
  logs: StreamLogItem[];
  wsState: WsConnectionState;
  onClear: () => void;
  sessionId?: string;
  instances?: BranchInstance[];
  activeTab?: "logs" | "terminal";
  onTabChange?: (tab: "logs" | "terminal") => void;
  selectedTerminalBranch?: string;
  onSelectTerminalBranch?: (branch: string) => void;
}

export function MultiBranchLogDrawer({
  branches,
  serviceNames,
  logs,
  wsState,
  onClear,
  sessionId,
  instances = [],
  activeTab: activeTabProp,
  onTabChange,
  selectedTerminalBranch: selectedTerminalBranchProp,
  onSelectTerminalBranch,
}: MultiBranchLogDrawerProps) {
  const [isCollapsed, setIsCollapsed] = useState(false);
  const [heightPx, setHeightPx] = useState(260);
  const [isResizing, setIsResizing] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const [selectedBranch, setSelectedBranch] = useState<string>("all");
  const [selectedService, setSelectedService] = useState<string>("all");
  const [isMaximized, setIsMaximized] = useState(false);

  const [internalTab, setInternalTab] = useState<"logs" | "terminal">("logs");
  const activeTab = activeTabProp ?? internalTab;
  const setActiveTab = onTabChange ?? setInternalTab;

  const [internalTerminalBranch, setInternalTerminalBranch] = useState<string>(
    branches[0] || "main"
  );
  const selectedTerminalBranch =
    selectedTerminalBranchProp ?? internalTerminalBranch;
  const setSelectedTerminalBranch =
    onSelectTerminalBranch ?? setInternalTerminalBranch;

  const scrollRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!isResizing) return;

    const onMove = (e: MouseEvent) => {
      const next = window.innerHeight - e.clientY - 40;
      if (next >= 120) {
        setIsCollapsed(false);
        setIsMaximized(false);
        setHeightPx(Math.min(Math.floor(window.innerHeight * 0.85), Math.max(140, next)));
      }
    };
    const onUp = () => setIsResizing(false);

    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    window.addEventListener("blur", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      window.removeEventListener("blur", onUp);
    };
  }, [isResizing]);

  const serviceOptions = useMemo(() => {
    const set = new Set<string>(serviceNames);
    for (const item of logs) {
      if (item.service && item.service !== "runtime" && item.service !== "build") {
        set.add(item.service);
      }
    }
    return Array.from(set);
  }, [serviceNames, logs]);

  const filteredLogs = useMemo(() => {
    return logs.filter((entry) => {
      if (selectedBranch !== "all" && entry.branch !== selectedBranch) {
        return false;
      }
      if (selectedService !== "all") {
        const svcMatch = entry.service.toLowerCase() === selectedService.toLowerCase();
        const tagMatch = entry.line
          .toLowerCase()
          .startsWith(`[${selectedService.toLowerCase()}]`);
        if (!svcMatch && !tagMatch) {
          return false;
        }
      }
      return true;
    });
  }, [logs, selectedBranch, selectedService]);

  const { windowSlice, handleScroll } = useVirtualLogWindow(
    scrollRef,
    filteredLogs.length,
    autoScroll,
    !isCollapsed && activeTab === "logs"
  );

  const visibleLogs = useMemo(
    () => filteredLogs.slice(windowSlice.startIdx, windowSlice.endIdx),
    [filteredLogs, windowSlice.startIdx, windowSlice.endIdx]
  );

  useEffect(() => {
    if (!autoScroll || isCollapsed || activeTab !== "logs" || !scrollRef.current) return;
    scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [filteredLogs.length, autoScroll, isCollapsed, activeTab]);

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

  const currentInstance = useMemo(() => {
    return (
      instances.find((i) => i.branch_name === selectedTerminalBranch) ||
      instances[0] ||
      null
    );
  }, [instances, selectedTerminalBranch]);

  const effectiveHeight = isMaximized ? Math.min(680, window.innerHeight - 150) : heightPx;

  return (
    <section className="flex shrink-0 flex-col border-t border-[#E4E4E7] bg-[#FFFFFF]">
      {isResizing && (
        <div className="fixed inset-0 z-50 cursor-row-resize select-none" />
      )}

      <div
        role="separator"
        aria-orientation="horizontal"
        onMouseDown={(e) => {
          e.preventDefault();
          setIsResizing(true);
        }}
        onDoubleClick={() => {
          setIsMaximized(false);
          setHeightPx(260);
          setIsCollapsed((v) => !v);
        }}
        title="Drag to resize drawer · Double-click to toggle/reset"
        className={`group flex h-1.5 w-full cursor-row-resize items-center justify-center bg-[#E4E4E7] transition-colors hover:bg-[#0891B2] ${
          isResizing ? "bg-[#0891B2]" : ""
        }`}
      >
        <span
          className={`h-0.5 w-10 rounded-full transition-colors ${
            isResizing ? "bg-[#FFFFFF]" : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
          }`}
        />
      </div>

      {/* Drawer header */}
      <div className="flex items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1.5">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setIsCollapsed((v) => !v)}
            title={isCollapsed ? "Expand drawer" : "Collapse drawer"}
            className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 text-xs text-[#52525B] hover:text-[#18181B]"
          >
            {isCollapsed ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
          </button>

          {/* Unified Tab Switcher: Logs vs Terminal */}
          <div className="inline-flex items-center rounded border border-[#E4E4E7] bg-[#E4E4E7]/60 p-0.5">
            <button
              type="button"
              onClick={() => {
                setIsCollapsed(false);
                setActiveTab("logs");
              }}
              className={`inline-flex items-center gap-1.5 rounded px-2.5 py-0.5 text-xs font-medium transition-colors ${
                activeTab === "logs"
                  ? "bg-[#FFFFFF] text-[#0891B2] shadow-sm"
                  : "text-[#52525B] hover:text-[#18181B]"
              }`}
            >
              <Terminal className="h-3.5 w-3.5" />
              <span>{branches.length > 1 ? "Multiplexed Logs" : "Build & Runtime Logs"}</span>
              <span className="rounded bg-[#F4F4F5] px-1 py-0.2 font-mono text-[10px] text-[#52525B]">
                {filteredLogs.length}
              </span>
            </button>

            {sessionId && (
              <button
                type="button"
                onClick={() => {
                  setIsCollapsed(false);
                  setActiveTab("terminal");
                }}
                className={`inline-flex items-center gap-1.5 rounded px-2.5 py-0.5 text-xs font-medium transition-colors ${
                  activeTab === "terminal"
                    ? "bg-[#FFFFFF] text-[#0891B2] shadow-sm"
                    : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <span className="relative flex h-2 w-2">
                  <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-[#10B981] opacity-75"></span>
                  <span className="relative inline-flex h-2 w-2 rounded-full bg-[#10B981]"></span>
                </span>
                <span>Terminal</span>
                <span className="rounded bg-[#0891B2]/10 px-1 py-0.2 font-mono text-[9.5px] uppercase text-[#0891B2]">
                  Interactive
                </span>
              </button>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2">
          {!isCollapsed && activeTab === "logs" && (
            <>
              <span className="inline-flex items-center gap-1 font-mono text-[10px] text-[#52525B]">
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    wsState === "live"
                      ? "bg-[#0891B2]"
                      : wsState === "connecting" || wsState === "reconnecting"
                      ? "bg-[#52525B]"
                      : "bg-[#E4E4E7]"
                  }`}
                />
                {wsState === "live" ? "WS Live" : wsState}
              </span>

              <button
                type="button"
                onClick={() => setAutoScroll((v) => !v)}
                className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                  autoScroll
                    ? "border-[#0891B2]/50 bg-[#0891B2]/10 text-[#0891B2]"
                    : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B]"
                }`}
              >
                {autoScroll ? "Auto-scroll" : "Paused"}
              </button>

              <button
                type="button"
                onClick={onClear}
                title="Clear log buffer"
                className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 text-[10px] font-medium text-[#52525B] hover:border-[#52525B] hover:text-[#18181B]"
              >
                <Trash2 className="h-3 w-3" />
                Clear
              </button>
            </>
          )}

          {!isCollapsed && (
            <button
              type="button"
              onClick={() => setIsMaximized((v) => !v)}
              title={isMaximized ? "Restore drawer height" : "Maximize drawer height"}
              className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 text-[10px] font-medium text-[#52525B] hover:border-[#52525B] hover:text-[#18181B]"
            >
              {isMaximized ? <Minimize2 className="h-3 w-3" /> : <Maximize2 className="h-3 w-3" />}
              <span>{isMaximized ? "Restore" : "Maximize"}</span>
            </button>
          )}
        </div>
      </div>

      {!isCollapsed && (
        <div style={{ height: `${effectiveHeight}px` }} className="flex flex-col">
          {activeTab === "terminal" && sessionId ? (
            <div className="flex h-full flex-col">
              {/* Branch switcher for multi-instance sessions */}
              {instances.length > 1 && (
                <div className="flex items-center gap-1.5 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1">
                  <span className="font-mono text-[10px] uppercase text-[#52525B]">
                    Sandbox Branch:
                  </span>
                  {instances.map((inst) => (
                    <button
                      key={inst.instance_id}
                      type="button"
                      onClick={() => setSelectedTerminalBranch(inst.branch_name)}
                      className={`rounded border px-2 py-0.5 font-mono text-[10.5px] transition-colors ${
                        (selectedTerminalBranch || branches[0]) === inst.branch_name
                          ? "border-[#0891B2] bg-[#0891B2]/10 text-[#0891B2]"
                          : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B] hover:text-[#18181B]"
                      }`}
                    >
                      {inst.branch_name}
                    </button>
                  ))}
                </div>
              )}

              <div className="flex-1 min-h-0">
                <TerminalPane
                  sessionId={sessionId}
                  instanceId={currentInstance?.instance_id}
                  branchName={selectedTerminalBranch || branches[0]}
                  containerId={currentInstance?.container_id}
                  terminalAvailable={currentInstance?.terminal_available}
                  status={currentInstance?.status}
                  isMaximized={isMaximized}
                  onToggleMaximize={() => setIsMaximized((v) => !v)}
                />
              </div>
            </div>
          ) : (
            <>
              {/* Filter pill rows for logs */}
              {(branches.length > 1 || serviceOptions.length > 0) && (
                <div className="flex flex-col gap-1 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1.5">
                  {branches.length > 1 && (
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="mr-1 font-mono text-[10px] font-medium uppercase text-[#52525B]">
                        Branch:
                      </span>
                      <button
                        type="button"
                        onClick={() => setSelectedBranch("all")}
                        className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                          selectedBranch === "all"
                            ? "border-[#0891B2] bg-[#0891B2] text-[#FFFFFF]"
                            : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:text-[#18181B]"
                        }`}
                      >
                        All
                      </button>
                      {branches.map((branch) => (
                        <button
                          key={branch}
                          type="button"
                          onClick={() => setSelectedBranch(branch)}
                          className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                            selectedBranch === branch
                              ? "border-[#0891B2] bg-[#0891B2] text-[#FFFFFF]"
                              : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:border-[#0891B2]/50 hover:text-[#18181B]"
                          }`}
                        >
                          {branch}
                        </button>
                      ))}
                    </div>
                  )}

                  {serviceOptions.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="mr-1 font-mono text-[10px] font-medium uppercase text-[#52525B]">
                        Service:
                      </span>
                      <button
                        type="button"
                        onClick={() => setSelectedService("all")}
                        className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                          selectedService === "all"
                            ? "border-[#18181B] bg-[#18181B] text-[#FFFFFF]"
                            : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:text-[#18181B]"
                        }`}
                      >
                        All
                      </button>
                      {serviceOptions.map((svc) => (
                        <button
                          key={svc}
                          type="button"
                          onClick={() => setSelectedService(svc)}
                          className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                            selectedService === svc
                              ? "border-[#18181B] bg-[#18181B] text-[#FFFFFF]"
                              : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:border-[#18181B]/40 hover:text-[#18181B]"
                          }`}
                        >
                          [{svc}]
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}

              <div
                ref={scrollRef}
                onScroll={handleScroll}
                className="flex-1 overflow-y-auto bg-[#FFFFFF] px-3 py-2 font-mono text-[11.5px] leading-relaxed text-[#18181B]"
              >
                {filteredLogs.length === 0 ? (
                  <div className="flex h-full items-center justify-center text-xs text-[#52525B]">
                    {branches.length > 1
                      ? "Waiting for multiplexed branch build & runtime logs..."
                      : "Waiting for build & runtime logs..."}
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
                      const isErr = entry.line.includes("ERROR:");
                      const isSys =
                        entry.service === "branchbox" || entry.service === "detector";
                      return (
                        <div
                          key={entry.id}
                          className="flex items-start gap-2 rounded px-1 py-0.5 hover:bg-[#F4F4F5]"
                        >
                          <span className="shrink-0 select-none text-[10px] text-[#52525B]/70">
                            {formatTime(entry.timestamp)}
                          </span>
                          <span className="shrink-0 select-none rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1 text-[10px] text-[#18181B]">
                            {entry.branch}
                          </span>
                          <span
                            className={`shrink-0 select-none rounded px-1 text-[10px] ${
                              isSys
                                ? "bg-[#0891B2]/10 text-[#0891B2]"
                                : "bg-[#F4F4F5] text-[#52525B]"
                            }`}
                          >
                            {entry.service}
                          </span>
                          <span
                            className={`min-w-0 whitespace-pre-wrap break-all ${
                              isErr
                                ? "font-medium text-[#B91C1C]"
                                : isSys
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
            </>
          )}
        </div>
      )}
    </section>
  );
}
