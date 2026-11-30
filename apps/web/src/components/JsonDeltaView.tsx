"use client";

import { useState } from "react";
import { ArrowRight, ChevronDown, ChevronRight } from "lucide-react";
import { FieldDiff, FieldDiffKind, RuntimeDeltaEvent } from "./types";

interface JsonDeltaViewProps {
  delta: RuntimeDeltaEvent;
}

function formatJsonValue(value: unknown): string {
  if (value === undefined) return "—";
  if (value === null) return "null";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function formatNumericDelta(diff: FieldDiff): string | null {
  if (diff.numeric_delta === null || diff.numeric_delta === undefined) return null;
  const sign = diff.numeric_delta > 0 ? "+" : "";
  const numStr = `${sign}${Number(diff.numeric_delta.toFixed(4))}`;
  if (diff.pct_delta !== null && diff.pct_delta !== undefined) {
    const pctSign = diff.pct_delta > 0 ? "+" : "";
    return `${numStr} / ${pctSign}${diff.pct_delta.toFixed(1)}%`;
  }
  return numStr;
}

function diffKindBadge(kind: FieldDiffKind): { label: string; cls: string } {
  switch (kind) {
    case "added":
      return {
        label: "ADDED",
        cls: "border-[#0891B2]/40 bg-[#0891B2]/10 text-[#0891B2]",
      };
    case "removed":
      return {
        label: "REMOVED",
        cls: "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]",
      };
    case "type_changed":
      return {
        label: "TYPE",
        cls: "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]",
      };
    case "changed":
    default:
      return {
        label: "CHANGED",
        cls: "border-[#18181B]/25 bg-[#F4F4F5] text-[#18181B]",
      };
  }
}

export function JsonDeltaView({ delta }: JsonDeltaViewProps) {
  const [showRawPayloads, setShowRawPayloads] = useState(false);

  const latencySign = delta.latency_diff_ms > 0 ? "+" : "";
  const latencyFaster = delta.latency_diff_ms < 0;
  const latencySlower = delta.latency_diff_ms > 0;

  return (
    <div className="flex flex-col gap-3 bg-[#FFFFFF] p-3 text-xs">
      {/* Header summary */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] pb-2.5">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-[#18181B]">
            {delta.channel === "ws_frame" ? "WS" : "HTTP"}
          </span>
          <span className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10.5px] font-semibold text-[#0891B2]">
            {delta.method}
          </span>
          <span className="truncate font-mono text-xs font-medium text-[#18181B]">
            {delta.endpoint}
          </span>
          {delta.correlation_id && (
            <span className="rounded border border-[#0891B2]/30 bg-[#0891B2]/10 px-1.5 py-0.5 font-mono text-[10px] text-[#0891B2]">
              replay:{delta.correlation_id.slice(-6)}
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2 font-mono text-[11px]">
          {delta.channel === "http" && (
            <span
              className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 ${
                delta.status_mismatch
                  ? "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]"
                  : "border-[#E4E4E7] bg-[#F4F4F5] text-[#18181B]"
              }`}
            >
              <span>{delta.base_status ?? "—"}</span>
              <ArrowRight className="h-3 w-3" />
              <span>{delta.compare_status ?? "—"}</span>
            </span>
          )}

          <span className="inline-flex items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 text-[#18181B]">
            <span>{delta.base_latency_ms.toFixed(1)} ms</span>
            <ArrowRight className="h-3 w-3 text-[#52525B]" />
            <span>{delta.compare_latency_ms.toFixed(1)} ms</span>
            <span
              className={`rounded px-1 text-[10px] font-medium ${
                latencyFaster
                  ? "bg-[#0891B2]/10 text-[#0891B2]"
                  : latencySlower
                  ? "bg-[#FEF2F2] text-[#B91C1C]"
                  : "text-[#52525B]"
              }`}
            >
              {latencySign}
              {delta.latency_diff_ms.toFixed(1)} ms
            </span>
          </span>
        </div>
      </div>

      {/* Structural diffs */}
      {delta.diffs.length === 0 && !delta.status_mismatch ? (
        <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-3 py-2.5 font-mono text-[11px] text-[#52525B]">
          No payload divergence detected
          {delta.ignored_keys.length > 0
            ? ` (filtered volatile keys: ${delta.ignored_keys.join(", ")})`
            : ""}
          .
        </div>
      ) : delta.diffs.length === 0 && delta.status_mismatch ? (
        <div className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-2.5 font-mono text-[11px] text-[#B91C1C]">
          HTTP status code diverged ({delta.base_status} → {delta.compare_status}) with matching body.
        </div>
      ) : (
        <div className="overflow-x-auto rounded border border-[#E4E4E7]">
          <table className="w-full border-collapse text-left font-mono text-[11px]">
            <thead>
              <tr className="border-b border-[#E4E4E7] bg-[#F4F4F5] text-[10px] uppercase text-[#52525B]">
                <th className="px-2.5 py-1.5 font-medium">Field Path</th>
                <th className="px-2.5 py-1.5 font-medium">Kind</th>
                <th className="px-2.5 py-1.5 font-medium">{delta.base_branch}</th>
                <th className="px-2.5 py-1.5 font-medium">{delta.compare_branch}</th>
                <th className="px-2.5 py-1.5 font-medium">Delta</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#E4E4E7] bg-[#FFFFFF]">
              {delta.diffs.map((diff, idx) => {
                const badge = diffKindBadge(diff.kind);
                const numBadge = formatNumericDelta(diff);
                const isPos = (diff.numeric_delta ?? 0) > 0;
                return (
                  <tr key={`${diff.path}-${idx}`} className="hover:bg-[#F4F4F5]/60">
                    <td className="max-w-[220px] truncate px-2.5 py-1.5 font-medium text-[#18181B]" title={diff.path}>
                      {diff.path}
                    </td>
                    <td className="px-2.5 py-1.5">
                      <span className={`inline-block rounded border px-1.5 py-0.5 text-[9.5px] font-semibold ${badge.cls}`}>
                        {badge.label}
                      </span>
                    </td>
                    <td className="max-w-[200px] truncate px-2.5 py-1.5 text-[#52525B]" title={formatJsonValue(diff.base_value)}>
                      {formatJsonValue(diff.base_value)}
                    </td>
                    <td className="max-w-[200px] truncate px-2.5 py-1.5 text-[#18181B]" title={formatJsonValue(diff.compare_value)}>
                      {formatJsonValue(diff.compare_value)}
                    </td>
                    <td className="whitespace-nowrap px-2.5 py-1.5">
                      {numBadge ? (
                        <span
                          className={`inline-block rounded border px-1.5 py-0.5 text-[10px] font-semibold ${
                            isPos
                              ? "border-[#0891B2]/40 bg-[#0891B2]/10 text-[#0891B2]"
                              : "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]"
                          }`}
                        >
                          [{numBadge}]
                        </span>
                      ) : (
                        <span className="text-[#52525B]">—</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* Non-JSON text diff preview */}
      {(delta.base_text !== null && delta.base_text !== undefined) ||
      (delta.compare_text !== null && delta.compare_text !== undefined) ? (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2">
            <div className="mb-1 font-mono text-[10px] font-semibold uppercase text-[#52525B]">
              {delta.base_branch} text
            </div>
            <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-all font-mono text-[10.5px] text-[#18181B]">
              {delta.base_text || "(empty)"}
            </pre>
          </div>
          <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2">
            <div className="mb-1 font-mono text-[10px] font-semibold uppercase text-[#0891B2]">
              {delta.compare_branch} text
            </div>
            <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-all font-mono text-[10.5px] text-[#18181B]">
              {delta.compare_text || "(empty)"}
            </pre>
          </div>
        </div>
      ) : null}

      {/* Collapsible filtered JSON payloads */}
      {(delta.base_payload !== null && delta.base_payload !== undefined) ||
      (delta.compare_payload !== null && delta.compare_payload !== undefined) ? (
        <div>
          <button
            type="button"
            onClick={() => setShowRawPayloads((v) => !v)}
            className="inline-flex items-center gap-1 font-mono text-[10.5px] text-[#52525B] hover:text-[#0891B2]"
          >
            {showRawPayloads ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
            <span>{showRawPayloads ? "Hide" : "Inspect"} filtered JSON payloads</span>
          </button>

          {showRawPayloads && (
            <div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-2">
              <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2">
                <div className="mb-1 font-mono text-[10px] font-semibold uppercase text-[#52525B]">
                  {delta.base_branch}
                </div>
                <pre className="max-h-48 overflow-auto font-mono text-[10.5px] text-[#18181B]">
                  {JSON.stringify(delta.base_payload, null, 2)}
                </pre>
              </div>
              <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2">
                <div className="mb-1 font-mono text-[10px] font-semibold uppercase text-[#0891B2]">
                  {delta.compare_branch}
                </div>
                <pre className="max-h-48 overflow-auto font-mono text-[10.5px] text-[#18181B]">
                  {JSON.stringify(delta.compare_payload, null, 2)}
                </pre>
              </div>
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}
