"use client";

import dynamic from "next/dynamic";
import { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, ChevronUp, Copy, FileText, Maximize2, Minimize2, Terminal, Trash2 } from "lucide-react";
import { copyTextToClipboard, formatLogEntriesForCopy } from "../lib/clipboard";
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

export const DRAWER_HEADER_HEIGHT_PX = 36;
export const DRAWER_MIN_OPEN_HEIGHT_PX = 110;
export const DRAWER_COLLAPSE_THRESHOLD_PX = 65;
export const DRAWER_EXPAND_THRESHOLD_PX = 85;
export const DRAWER_DEFAULT_HEIGHT_PX = 260;

export function resolveBottomDrawerDragState({
  clientY,
  bottomY,
  viewportHeight,
  wasCollapsed,
}: {
  clientY: number;
  bottomY: number;
  viewportHeight: number;
  wasCollapsed: boolean;
}): { collapsed: boolean; heightPx?: number } {
  const rawBodyHeight = bottomY - clientY - DRAWER_HEADER_HEIGHT_PX;
  const maxOpenHeight = Math.max(220, Math.floor(viewportHeight * 0.85));

  if (wasCollapsed) {
    if (rawBodyHeight >= DRAWER_EXPAND_THRESHOLD_PX) {
      return {
        collapsed: false,
        heightPx: Math.min(maxOpenHeight, Math.max(DRAWER_MIN_OPEN_HEIGHT_PX, rawBodyHeight)),
      };
    }
    return { collapsed: true };
  }

  if (rawBodyHeight < DRAWER_COLLAPSE_THRESHOLD_PX) {
    return { collapsed: true };
  }

  return {
    collapsed: false,
    heightPx: Math.min(maxOpenHeight, Math.max(DRAWER_MIN_OPEN_HEIGHT_PX, rawBodyHeight)),
  };
}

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
  const [heightPx, setHeightPx] = useState(DRAWER_DEFAULT_HEIGHT_PX);
  const [isResizing, setIsResizing] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const [selectedBranch, setSelectedBranch] = useState<string>("all");
  const [selectedService, setSelectedService] = useState<string>("all");
  const [isMaximized, setIsMaximized] = useState(false);
  const [copiedLogsLabel, setCopiedLogsLabel] = useState<string | null>(null);
  const [allLogsSelected, setAllLogsSelected] = useState(false);
  const copiedLogsTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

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

  const sectionRef = useRef<HTMLElement | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const isCollapsedRef = useRef(isCollapsed);
  const lastRestoreHeightRef = useRef(DRAWER_DEFAULT_HEIGHT_PX);

  useEffect(() => {
    return () => {
      if (copiedLogsTimerRef.current) {
        clearTimeout(copiedLogsTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    isCollapsedRef.current = isCollapsed;
  }, [isCollapsed]);

  useEffect(() => {
    if (!isCollapsed && heightPx >= 140) {
      lastRestoreHeightRef.current = heightPx;
    }
  }, [isCollapsed, heightPx]);

  useEffect(() => {
    if (!isResizing) return;

    const applyDragY = (clientY: number) => {
      const rectBottom = sectionRef.current?.getBoundingClientRect().bottom;
      const bottomY = rectBottom && rectBottom > 0 ? rectBottom : window.innerHeight;
      const resolved = resolveBottomDrawerDragState({
        clientY,
        bottomY,
        viewportHeight: window.innerHeight || 900,
        wasCollapsed: isCollapsedRef.current,
      });

      if (resolved.collapsed) {
        if (!isCollapsedRef.current) {
          isCollapsedRef.current = true;
          setIsCollapsed(true);
          setIsMaximized(false);
          setHeightPx(lastRestoreHeightRef.current);
        }
        return;
      }

      isCollapsedRef.current = false;
      setIsCollapsed(false);
      setIsMaximized(false);
      if (resolved.heightPx !== undefined) {
        setHeightPx(resolved.heightPx);
      }
    };

    const onMove = (e: MouseEvent) => applyDragY(e.clientY);
    const onTouchMove = (e: TouchEvent) => {
      if (e.touches[0]) {
        applyDragY(e.touches[0].clientY);
      }
    };
    const onUp = () => setIsResizing(false);

    window.addEventListener("mousemove", onMove);
    window.addEventListener("touchmove", onTouchMove, { passive: true });
    window.addEventListener("mouseup", onUp);
    window.addEventListener("touchend", onUp);
    window.addEventListener("blur", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("touchmove", onTouchMove);
      window.removeEventListener("mouseup", onUp);
      window.removeEventListener("touchend", onUp);
      window.removeEventListener("blur", onUp);
    };
  }, [isResizing]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey) return;
      const key = e.key.toLowerCase();
      if (key !== "j" && e.key !== "`") return;
      const target = e.target as HTMLElement | null;
      const isTextInput =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.isContentEditable) &&
        !target.closest(".xterm");
      if (isTextInput) return;

      if (key === "j") {
        e.preventDefault();
        setIsCollapsed((v) => !v);
      } else if (e.key === "`" && sessionId) {
        e.preventDefault();
        if (isCollapsedRef.current || activeTab !== "terminal") {
          setIsCollapsed(false);
          setActiveTab("terminal");
        } else {
          setIsCollapsed(true);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeTab, sessionId, setActiveTab]);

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

  const handleTabClick = (tab: "logs" | "terminal") => {
    setAllLogsSelected(false);
    if (!isCollapsed && activeTab === tab) {
      setIsCollapsed(true);
      return;
    }
    setIsCollapsed(false);
    setActiveTab(tab);
  };

  const handleCopyAllLogs = async () => {
    if (filteredLogs.length === 0) return;
    const formatted = formatLogEntriesForCopy(filteredLogs);
    if (!formatted) return;
    const ok = await copyTextToClipboard(formatted);
    if (ok) {
      if (copiedLogsTimerRef.current) {
        clearTimeout(copiedLogsTimerRef.current);
      }
      setCopiedLogsLabel(`Copied ${filteredLogs.length}`);
      copiedLogsTimerRef.current = setTimeout(() => {
        setCopiedLogsLabel(null);
        copiedLogsTimerRef.current = null;
      }, 1500);
    }
  };

  return (
    <section
      ref={sectionRef}
      data-collapsed={isCollapsed ? "true" : "false"}
      className="flex shrink-0 flex-col border-t border-[#E5E7EB] bg-[#FFFFFF]"
    >
      {isResizing && (
        <div className="fixed inset-0 z-50 cursor-row-resize select-none" />
      )}

      <div
        role="separator"
        aria-label="Resize bottom panel"
        aria-orientation="horizontal"
        aria-valuemin={0}
        aria-valuemax={85}
        aria-valuenow={isCollapsed ? 0 : Math.round((effectiveHeight / (typeof window !== "undefined" ? window.innerHeight || 900 : 900)) * 100)}
        onMouseDown={(e) => {
          e.preventDefault();
          setIsResizing(true);
        }}
        onTouchStart={() => setIsResizing(true)}
        onDoubleClick={() => {
          setIsMaximized(false);
          setHeightPx(DRAWER_DEFAULT_HEIGHT_PX);
          setIsCollapsed((v) => !v);
        }}
        title={
          isCollapsed
            ? "Drag up to expand · Double-click or click a tab to restore"
            : "Drag to resize · Drag down to minimize · Double-click to collapse"
        }
        className={`group flex h-1.5 w-full cursor-row-resize items-center justify-center bg-transparent transition-colors hover:bg-[#0891B2]/20 ${
          isResizing ? "bg-[#0891B2]/25" : ""
        }`}
      >
        <span
          className={`h-0.5 w-8 rounded-full transition-colors ${
            isResizing
              ? "bg-[#0891B2]"
              : "bg-[#CBD5E1] group-hover:bg-[#0891B2]"
          }`}
        />
      </div>

      {/* Drawer header */}
      <div
        className={`flex h-9 shrink-0 items-center justify-between bg-[#FFFFFF] px-4 ${
          isCollapsed ? "" : "border-b border-[#E5E7EB]"
        }`}
      >
        <div role="tablist" aria-label="Workspace drawer panels" className="flex h-full items-center gap-4">
          <button
            type="button"
            role="tab"
            aria-selected={!isCollapsed && activeTab === "logs"}
            onClick={() => handleTabClick("logs")}
            className={`inline-flex h-full items-center gap-2 border-b-2 text-[12px] font-medium transition-colors duration-100 focus-visible:outline-none ${
              !isCollapsed && activeTab === "logs"
                ? "border-[#0891B2] text-[#111827]"
                : "border-transparent text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <FileText
              className={`h-3.5 w-3.5 ${!isCollapsed && activeTab === "logs" ? "text-[#0E7490]" : ""}`}
              aria-hidden="true"
            />
            <span>{branches.length > 1 ? "Multiplexed Logs" : "Build & Runtime Logs"}</span>
            {filteredLogs.length > 0 && (
              <span className="rounded bg-[#F8FAFC] px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-[#64748B]">
                {filteredLogs.length}
              </span>
            )}
          </button>

          {sessionId && (
            <button
              type="button"
              role="tab"
              aria-selected={!isCollapsed && activeTab === "terminal"}
              onClick={() => handleTabClick("terminal")}
              className={`inline-flex h-full items-center gap-2 border-b-2 text-[12px] font-medium transition-colors duration-100 focus-visible:outline-none ${
                !isCollapsed && activeTab === "terminal"
                  ? "border-[#0891B2] text-[#111827]"
                  : "border-transparent text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <Terminal
                className={`h-3.5 w-3.5 ${!isCollapsed && activeTab === "terminal" ? "text-[#0E7490]" : ""}`}
                aria-hidden="true"
              />
              <span>Terminal</span>
            </button>
          )}
        </div>

        <div className="flex items-center gap-2">
          {!isCollapsed && activeTab === "logs" && (
            <>
              <span className="inline-flex items-center gap-1 font-mono text-[10px] text-[#64748B]">
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    wsState === "live"
                      ? "bg-[#22C55E]"
                      : wsState === "connecting" || wsState === "reconnecting"
                      ? "bg-[#F59E0B]"
                      : "bg-[#E5E7EB]"
                  }`}
                />
                {wsState === "live" ? "WS Live" : wsState}
              </span>

              <button
                type="button"
                onClick={() => setAutoScroll((v) => !v)}
                className={`rounded border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                  autoScroll
                    ? "border-[#0891B2]/50 bg-[#ECFEFF] text-[#0E7490]"
                    : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B]"
                }`}
              >
                {autoScroll ? "Auto-scroll" : "Paused"}
              </button>

              <button
                type="button"
                onClick={() => void handleCopyAllLogs()}
                disabled={filteredLogs.length === 0}
                title={
                  filteredLogs.length > 0
                    ? `Copy all ${filteredLogs.length} filtered log lines`
                    : "No logs to copy"
                }
                aria-label="Copy all logs"
                className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#FFFFFF] px-2 py-0.5 text-[10px] font-medium text-[#64748B] hover:border-[#CBD5E1] hover:text-[#111827] disabled:cursor-not-allowed disabled:opacity-50"
              >
                {copiedLogsLabel ? (
                  <Check className="h-3 w-3 text-[#22C55E]" />
                ) : (
                  <Copy className="h-3 w-3" />
                )}
                <span>{copiedLogsLabel ?? "Copy Logs"}</span>
              </button>

              <button
                type="button"
                onClick={onClear}
                title="Clear log buffer"
                className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#FFFFFF] px-2 py-0.5 text-[10px] font-medium text-[#64748B] hover:border-[#CBD5E1] hover:text-[#111827]"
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
              title={isMaximized ? "Restore panel size" : "Maximize panel size"}
              className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#FFFFFF] px-2 py-0.5 text-[10px] font-medium text-[#64748B] hover:border-[#CBD5E1] hover:text-[#111827]"
            >
              {isMaximized ? <Minimize2 className="h-3 w-3" /> : <Maximize2 className="h-3 w-3" />}
              <span>{isMaximized ? "Restore" : "Maximize"}</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => setIsCollapsed((v) => !v)}
            aria-expanded={!isCollapsed}
            aria-label={isCollapsed ? "Expand bottom drawer" : "Collapse bottom drawer"}
            title={isCollapsed ? "Restore panel (Ctrl+J)" : "Minimize panel (Ctrl+J)"}
            className="inline-flex h-6 w-6 items-center justify-center rounded text-[#64748B] transition-colors duration-100 hover:bg-[#F1F5F9] hover:text-[#111827] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
          >
            {isCollapsed ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
          </button>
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
                tabIndex={0}
                aria-label="Build and runtime logs output"
                onScroll={handleScroll}
                onMouseDown={() => {
                  if (allLogsSelected) setAllLogsSelected(false);
                }}
                onKeyDown={(e) => {
                  const key = e.key.toLowerCase();
                  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && key === "a") {
                    if (filteredLogs.length > 0) {
                      e.preventDefault();
                      setAllLogsSelected(true);
                    }
                    return;
                  }
                  if ((e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey && key === "c") {
                    e.preventDefault();
                    void handleCopyAllLogs();
                    return;
                  }
                  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && key === "c") {
                    const domSel = typeof window !== "undefined" ? window.getSelection()?.toString() : "";
                    if (allLogsSelected || !domSel) {
                      e.preventDefault();
                      void handleCopyAllLogs();
                      setAllLogsSelected(false);
                    }
                  }
                }}
                onCopy={(e) => {
                  const domSel = typeof window !== "undefined" ? window.getSelection()?.toString() : "";
                  if (allLogsSelected || !domSel) {
                    const formatted = formatLogEntriesForCopy(filteredLogs);
                    if (formatted && e.clipboardData) {
                      e.preventDefault();
                      e.clipboardData.setData("text/plain", formatted);
                      setCopiedLogsLabel(`Copied ${filteredLogs.length}`);
                      if (copiedLogsTimerRef.current) {
                        clearTimeout(copiedLogsTimerRef.current);
                      }
                      copiedLogsTimerRef.current = setTimeout(() => {
                        setCopiedLogsLabel(null);
                        copiedLogsTimerRef.current = null;
                      }, 1500);
                    }
                    setAllLogsSelected(false);
                  }
                }}
                className={`flex-1 overflow-y-auto bg-[#FFFFFF] px-3 py-2 font-mono text-[11.5px] leading-relaxed text-[#18181B] focus:outline-none ${
                  allLogsSelected ? "bg-[#ECFEFF]/50" : ""
                }`}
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
