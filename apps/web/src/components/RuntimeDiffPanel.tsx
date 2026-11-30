"use client";

import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  ArrowRight,
  Plus,
  Send,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { ApiReplayBar } from "./ApiReplayBar";
import { JsonDeltaView } from "./JsonDeltaView";
import { StreamLogItem } from "./MultiBranchLogDrawer";
import { RuntimeDeltaEvent, TapChannel, getApiHttpBase } from "./types";

type SubTab = "stream" | "replay" | "synced_logs";
type ChannelFilter = "all" | TapChannel;

interface RuntimeDiffPanelProps {
  sessionId: string;
  baseBranch: string;
  compareBranch: string;
  hasSecondaryApi?: boolean;
  canReplay?: boolean;
  deltas: RuntimeDeltaEvent[];
  logs: StreamLogItem[];
  serviceNames: string[];
  onAddDelta: (delta: RuntimeDeltaEvent) => void;
  onClearDeltas: () => void;
  readOnly?: boolean;
}

export function RuntimeDiffPanel({
  sessionId,
  baseBranch,
  compareBranch,
  hasSecondaryApi = false,
  canReplay = true,
  deltas,
  logs,
  serviceNames,
  onAddDelta,
  onClearDeltas,
  readOnly = false,
}: RuntimeDiffPanelProps) {
  const [subTab, setSubTab] = useState<SubTab>("stream");
  const [onlyDivergences, setOnlyDivergences] = useState(false);
  const [channelFilter, setChannelFilter] = useState<ChannelFilter>("all");
  const [selectedDeltaId, setSelectedDeltaId] = useState<string | null>(null);
  const [ignoreKeys, setIgnoreKeys] = useState<string[]>([]);
  const [newIgnoreKey, setNewIgnoreKey] = useState("");
  const [logServiceFilter, setLogServiceFilter] = useState<string>("all");

  useEffect(() => {
    if (readOnly) return;
    let active = true;
    fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/deltas/ignore-keys`, {
      cache: "no-store",
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data: { keys?: string[] } | null) => {
        if (active && data && Array.isArray(data.keys)) {
          setIgnoreKeys(data.keys);
        }
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [sessionId, readOnly]);

  const updateIgnoreKeysRemote = async (nextKeys: string[]) => {
    setIgnoreKeys(nextKeys);
    try {
      const res = await fetch(
        `${getApiHttpBase()}/api/sessions/${sessionId}/deltas/ignore-keys`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keys: nextKeys }),
        }
      );
      if (res.ok) {
        const data = (await res.json()) as { keys?: string[] };
        if (Array.isArray(data.keys)) {
          setIgnoreKeys(data.keys);
        }
      }
    } catch {
      // Keep optimistic state if offline
    }
  };

  const handleAddIgnoreKey = () => {
    const clean = newIgnoreKey.trim();
    if (!clean) return;
    if (!ignoreKeys.includes(clean)) {
      void updateIgnoreKeysRemote([...ignoreKeys, clean]);
    }
    setNewIgnoreKey("");
  };

  const handleRemoveIgnoreKey = (target: string) => {
    void updateIgnoreKeysRemote(ignoreKeys.filter((k) => k !== target));
  };

  const filteredDeltas = useMemo(() => {
    const list = deltas.filter((d) => {
      if (onlyDivergences && !d.has_divergence) return false;
      if (channelFilter !== "all" && d.channel !== channelFilter) return false;
      return true;
    });
    return [...list].reverse();
  }, [deltas, onlyDivergences, channelFilter]);

  const selectedDelta = useMemo(() => {
    if (filteredDeltas.length === 0) return null;
    return (
      filteredDeltas.find((d) => d.delta_id === selectedDeltaId) ??
      filteredDeltas[0]
    );
  }, [filteredDeltas, selectedDeltaId]);

  const syncedBaseLogs = useMemo(() => {
    return logs.filter((entry) => {
      if (entry.branch !== baseBranch) return false;
      if (logServiceFilter !== "all") {
        const svcMatch = entry.service.toLowerCase() === logServiceFilter.toLowerCase();
        const tagMatch = entry.line
          .toLowerCase()
          .startsWith(`[${logServiceFilter.toLowerCase()}]`);
        if (!svcMatch && !tagMatch) return false;
      }
      return true;
    });
  }, [logs, baseBranch, logServiceFilter]);

  const syncedCompareLogs = useMemo(() => {
    return logs.filter((entry) => {
      if (entry.branch !== compareBranch) return false;
      if (logServiceFilter !== "all") {
        const svcMatch = entry.service.toLowerCase() === logServiceFilter.toLowerCase();
        const tagMatch = entry.line
          .toLowerCase()
          .startsWith(`[${logServiceFilter.toLowerCase()}]`);
        if (!svcMatch && !tagMatch) return false;
      }
      return true;
    });
  }, [logs, compareBranch, logServiceFilter]);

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

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-[#FFFFFF]">
      {/* Top Sub-Tab & Toolbar Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-2">
        <div className="inline-flex items-center rounded border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
          <button
            type="button"
            onClick={() => setSubTab("stream")}
            className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-[11px] font-medium transition-colors ${
              subTab === "stream"
                ? "bg-[#FFFFFF] text-[#0891B2]"
                : "text-[#52525B] hover:text-[#18181B]"
            }`}
          >
            <Activity className="h-3.5 w-3.5" />
            <span>{readOnly ? "Archived Deltas" : "Live Stream Diff"}</span>
            <span className="rounded bg-[#F4F4F5] px-1 font-mono text-[10px] text-[#52525B]">
              {deltas.length}
            </span>
          </button>

          {!readOnly && (
            <>
              <button
                type="button"
                onClick={() => setSubTab("replay")}
                className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-[11px] font-medium transition-colors ${
                  subTab === "replay"
                    ? "bg-[#FFFFFF] text-[#0891B2]"
                    : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <Send className="h-3.5 w-3.5" />
                <span>API Replay</span>
              </button>

              <button
                type="button"
                onClick={() => setSubTab("synced_logs")}
                className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-[11px] font-medium transition-colors ${
                  subTab === "synced_logs"
                    ? "bg-[#FFFFFF] text-[#0891B2]"
                    : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <Terminal className="h-3.5 w-3.5" />
                <span>Synced Logs</span>
              </button>
            </>
          )}
        </div>

        {subTab !== "synced_logs" ? (
          <div className="flex flex-wrap items-center gap-2">
            <label className="inline-flex cursor-pointer items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-1 text-[11px] font-medium text-[#18181B]">
              <input
                type="checkbox"
                checked={onlyDivergences}
                onChange={(e) => setOnlyDivergences(e.target.checked)}
                className="h-3.5 w-3.5 accent-[#0891B2]"
              />
              <span>Only Divergences</span>
            </label>

            <div className="inline-flex items-center rounded border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
              {(["all", "http", "ws_frame"] as ChannelFilter[]).map((ch) => (
                <button
                  key={ch}
                  type="button"
                  onClick={() => setChannelFilter(ch)}
                  className={`rounded px-2 py-0.5 font-mono text-[10.5px] transition-colors ${
                    channelFilter === ch
                      ? "bg-[#FFFFFF] font-medium text-[#0891B2]"
                      : "text-[#52525B] hover:text-[#18181B]"
                  }`}
                >
                  {ch === "all" ? "All" : ch === "http" ? "HTTP" : "WS"}
                </button>
              ))}
            </div>

            {!readOnly && (
              <button
                type="button"
                onClick={onClearDeltas}
                className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-1 text-[11px] font-medium text-[#52525B] hover:border-[#52525B] hover:text-[#18181B]"
              >
                <Trash2 className="h-3 w-3" />
                <span>Clear</span>
              </button>
            )}
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-1">
            <span className="mr-1 font-mono text-[10px] font-medium uppercase text-[#52525B]">
              Service:
            </span>
            <button
              type="button"
              onClick={() => setLogServiceFilter("all")}
              className={`rounded border px-2 py-0.5 font-mono text-[10px] ${
                logServiceFilter === "all"
                  ? "border-[#18181B] bg-[#18181B] text-[#FFFFFF]"
                  : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]"
              }`}
            >
              All
            </button>
            {serviceNames.map((svc) => (
              <button
                key={svc}
                type="button"
                onClick={() => setLogServiceFilter(svc)}
                className={`rounded border px-2 py-0.5 font-mono text-[10px] ${
                  logServiceFilter === svc
                    ? "border-[#18181B] bg-[#18181B] text-[#FFFFFF]"
                    : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]"
                }`}
              >
                [{svc}]
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Volatile Ignore-Keys Editor Bar */}
      {!readOnly && subTab !== "synced_logs" && (
        <div className="flex flex-wrap items-center gap-1.5 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1.5 text-[10.5px]">
          <span className="font-mono font-medium text-[#52525B]">Ignore keys:</span>
          {ignoreKeys.map((k) => (
            <span
              key={k}
              className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] text-[#18181B]"
            >
              <span>{k}</span>
              <button
                type="button"
                onClick={() => handleRemoveIgnoreKey(k)}
                aria-label={`Remove volatile key ${k}`}
                className="text-[#52525B] hover:text-[#B91C1C]"
              >
                <X className="h-2.5 w-2.5" />
              </button>
            </span>
          ))}
          <div className="inline-flex items-center gap-1">
            <input
              type="text"
              value={newIgnoreKey}
              onChange={(e) => setNewIgnoreKey(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleAddIgnoreKey();
                }
              }}
              placeholder="+ ignore key"
              aria-label="Add volatile JSON key to ignore"
              className="h-6 w-28 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 font-mono text-[10px] text-[#18181B] focus:border-[#0891B2] focus:outline-none"
            />
            <button
              type="button"
              onClick={handleAddIgnoreKey}
              className="inline-flex h-6 items-center gap-0.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 font-mono text-[10px] text-[#52525B] hover:border-[#0891B2] hover:text-[#0891B2]"
            >
              <Plus className="h-2.5 w-2.5" />
              Add
            </button>
          </div>
        </div>
      )}

      {/* Sub-Tab Bodies */}
      {subTab === "replay" && (
        <ApiReplayBar
          sessionId={sessionId}
          hasSecondaryApi={hasSecondaryApi}
          disabled={!canReplay}
          onReplayComplete={(delta) => {
            onAddDelta(delta);
            setSelectedDeltaId(delta.delta_id);
          }}
        />
      )}

      {subTab === "synced_logs" ? (
        <div className="grid min-h-0 flex-1 grid-cols-1 divide-y divide-[#E4E4E7] md:grid-cols-2 md:divide-x md:divide-y-0">
          {[
            { label: `BASE: ${baseBranch}`, items: syncedBaseLogs },
            { label: `COMPARE: ${compareBranch}`, items: syncedCompareLogs },
          ].map((col, idx) => (
            <div key={idx} className="flex min-h-0 flex-col bg-[#FFFFFF]">
              <div className="border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1.5 font-mono text-[10.5px] font-semibold text-[#18181B]">
                {col.label} ({col.items.length})
              </div>
              <div className="flex-1 overflow-y-auto p-2 font-mono text-[11px] leading-relaxed">
                {col.items.length === 0 ? (
                  <div className="flex h-full items-center justify-center text-xs text-[#52525B]">
                    Waiting for log lines...
                  </div>
                ) : (
                  col.items.map((entry) => {
                    const isErr =
                      entry.line.includes("[FATAL]") || entry.line.includes("ERROR");
                    return (
                      <div
                        key={entry.id}
                        className="flex items-start gap-2 rounded px-1 py-0.5 hover:bg-[#F4F4F5]"
                      >
                        <span className="shrink-0 text-[10px] text-[#52525B]">
                          {formatTime(entry.timestamp)}
                        </span>
                        <span className="shrink-0 rounded bg-[#F4F4F5] px-1 text-[10px] text-[#52525B]">
                          {entry.service}
                        </span>
                        <span
                          className={`min-w-0 whitespace-pre-wrap break-all ${
                            isErr ? "font-medium text-[#B91C1C]" : "text-[#18181B]"
                          }`}
                        >
                          {entry.line}
                        </span>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          ))}
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          {/* Captured paired events list */}
          <div className="h-48 w-full shrink-0 overflow-y-auto border-b border-[#E4E4E7] bg-[#F4F4F5] md:h-auto md:w-[340px] md:border-b-0 md:border-r">
            {filteredDeltas.length === 0 ? (
              <div className="flex h-full items-center justify-center p-4 text-center text-xs text-[#52525B]">
                {deltas.length === 0
                  ? "Interact with either branch preview or use API Replay to capture live HTTP & WebSocket runtime diffs."
                  : "No events match the active filters."}
              </div>
            ) : (
              <div className="divide-y divide-[#E4E4E7]">
                {filteredDeltas.map((d) => {
                  const active = selectedDelta?.delta_id === d.delta_id;
                  const latSign = d.latency_diff_ms > 0 ? "+" : "";
                  return (
                    <button
                      key={d.delta_id}
                      type="button"
                      onClick={() => setSelectedDeltaId(d.delta_id)}
                      className={`flex w-full flex-col gap-1 px-3 py-2 text-left transition-colors ${
                        active
                          ? "bg-[#FFFFFF] ring-1 ring-inset ring-[#0891B2]"
                          : "bg-transparent hover:bg-[#FFFFFF]/80"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-1.5 font-mono text-[10.5px]">
                          <span className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1 py-0.5 text-[9.5px] font-semibold text-[#52525B]">
                            {d.channel === "ws_frame" ? "WS" : d.method}
                          </span>
                          <span className="truncate font-medium text-[#18181B]">
                            {d.endpoint}
                          </span>
                        </div>

                        {d.has_divergence ? (
                          <span className="shrink-0 rounded border border-[#0891B2]/40 bg-[#0891B2]/10 px-1.5 py-0.5 font-mono text-[9.5px] font-semibold text-[#0891B2]">
                            {d.diffs.length > 0 ? `${d.diffs.length} diff` : "status"}
                          </span>
                        ) : (
                          <span className="shrink-0 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[9.5px] text-[#52525B]">
                            match
                          </span>
                        )}
                      </div>

                      <div className="flex items-center justify-between font-mono text-[10px] text-[#52525B]">
                        <span className="inline-flex items-center gap-1">
                          {d.channel === "http" && (
                            <>
                              <span
                                className={
                                  d.status_mismatch ? "font-semibold text-[#B91C1C]" : ""
                                }
                              >
                                {d.base_status}
                              </span>
                              <ArrowRight className="h-2.5 w-2.5" />
                              <span
                                className={
                                  d.status_mismatch ? "font-semibold text-[#B91C1C]" : ""
                                }
                              >
                                {d.compare_status}
                              </span>
                              <span className="mx-1 text-[#E4E4E7]">|</span>
                            </>
                          )}
                          <span>
                            {latSign}
                            {d.latency_diff_ms.toFixed(1)} ms
                          </span>
                        </span>
                        <span>{formatTime(d.timestamp)}</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          {/* Structural JSON delta view */}
          <div className="min-h-0 flex-1 overflow-y-auto bg-[#FFFFFF]">
            {selectedDelta ? (
              <JsonDeltaView delta={selectedDelta} />
            ) : (
              <div className="flex h-full items-center justify-center p-6 text-xs text-[#52525B]">
                Select a captured request or WebSocket frame to inspect structural deltas.
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
