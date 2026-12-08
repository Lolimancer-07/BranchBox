"use client";

import { useEffect, useRef, useState } from "react";
import { Check, CheckCircle2, Circle, Copy, RotateCcw, Wrench } from "lucide-react";
import { mark, measure } from "../lib/perf";
import { ViewportMode } from "../lib/workspace-format";
import { BranchInstance, BranchStatus } from "./types";

interface BranchPreviewPaneProps {
  instance: BranchInstance;
  isDraggingDivider: boolean;
  latestLog?: string;
  onRetryWithOverrides?: (instance: BranchInstance) => void;
  viewport?: ViewportMode;
  customWidthPx?: number;
  onViewportChange?: (mode: ViewportMode) => void;
  onCustomWidthChange?: (widthPx: number) => void;
  reloadNonce?: number;
}

const PIPELINE_STAGES: { key: BranchStatus; label: string }[] = [
  { key: "queued", label: "Queued" },
  { key: "cloning", label: "Shallow Clone" },
  { key: "building", label: "Build Image" },
  { key: "starting", label: "Isolated Net & Health" },
];

export function formatHealthProbeStatus(instance: BranchInstance): string | null {
  if (instance.status !== "starting") return null;
  const services = instance.services || [];
  if (services.length === 0) {
    return "waiting on container listener & Traefik route";
  }

  const parts = services.map((svc) => {
    const portSuffix = svc.port ? ` :${svc.port}` : "";
    const ready =
      svc.state === "RUNNING" &&
      (svc.port == null || svc.port_open === true) &&
      (!svc.is_primary_web || svc.http_ok === true);
    if (ready) {
      return `${svc.name}${portSuffix} ready`;
    }

    const detail = (svc.detail || "").trim();
    if (detail.toLowerCase().includes("traefik")) {
      return detail;
    }
    const httpMatch = detail.match(/^HTTP\s+(\d{3})$/i);
    if (httpMatch) {
      return `waiting on ${svc.name}${portSuffix} (${httpMatch[1]})`;
    }
    const reason = detail || svc.state;
    return `waiting on ${svc.name}${portSuffix} (${reason})`;
  });

  return parts.join(" · ");
}

export function BranchPreviewPane({
  instance,
  isDraggingDivider,
  latestLog,
  onRetryWithOverrides,
  viewport: controlledViewport,
  customWidthPx: controlledCustomWidth,
  onViewportChange,
  onCustomWidthChange,
  reloadNonce = 0,
}: BranchPreviewPaneProps) {
  const [internalViewport, setInternalViewport] = useState<ViewportMode>("full");
  const [internalCustomWidthPx, setInternalCustomWidthPx] = useState<number>(960);
  const [resizingEdge, setResizingEdge] = useState<"left" | "right" | null>(null);
  const [copiedDiagnostics, setCopiedDiagnostics] = useState(false);
  const [buildElapsedSec, setBuildElapsedSec] = useState(0);
  const previewContainerRef = useRef<HTMLDivElement | null>(null);

  const viewport = controlledViewport ?? internalViewport;
  const customWidthPx = controlledCustomWidth ?? internalCustomWidthPx;
  const setViewport = onViewportChange ?? setInternalViewport;
  const setCustomWidthPx = onCustomWidthChange ?? setInternalCustomWidthPx;

  const handleCopyDiagnostics = () => {
    const payload = {
      instance_id: instance.instance_id,
      branch_name: instance.branch_name,
      status: instance.status,
      mode: instance.mode,
      effective_config_source: instance.effective_config_source ?? null,
      error_code: instance.diagnostic?.error_code ?? instance.error_code ?? null,
      error: instance.error ?? null,
      diagnostic: instance.diagnostic ?? null,
      timings: instance.timings ?? null,
      backing_services: instance.backing_services ?? [],
    };
    try {
      void navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
      setCopiedDiagnostics(true);
      setTimeout(() => setCopiedDiagnostics(false), 1500);
    } catch {
      // Clipboard unavailable
    }
  };

  useEffect(() => {
    if (!resizingEdge) return;

    const handleMove = (e: MouseEvent) => {
      if (!previewContainerRef.current) return;
      const rect = previewContainerRef.current.getBoundingClientRect();
      const centerX = rect.left + rect.width / 2;
      const distFromCenter = Math.abs(e.clientX - centerX);
      const maxAvailable = Math.max(320, Math.floor(rect.width - 20));
      const nextWidth = Math.round(Math.min(maxAvailable, Math.max(320, distFromCenter * 2)));
      setViewport("custom");
      setCustomWidthPx(nextWidth);
    };

    const stopResize = () => setResizingEdge(null);

    window.addEventListener("mousemove", handleMove);
    window.addEventListener("mouseup", stopResize);
    window.addEventListener("blur", stopResize);
    return () => {
      window.removeEventListener("mousemove", handleMove);
      window.removeEventListener("mouseup", stopResize);
      window.removeEventListener("blur", stopResize);
    };
  }, [resizingEdge, setViewport, setCustomWidthPx]);

  const isRunning = instance.status === "running";
  const isFailed = instance.status === "failed";
  const isStopped = instance.status === "stopped";
  const isBuilding = !isRunning && !isFailed && !isStopped;
  const activeStageIdx = PIPELINE_STAGES.findIndex((s) => s.key === instance.status);
  const healthProbeStatus = formatHealthProbeStatus(instance);
  const stageStatusBanner =
    instance.status === "starting" ? healthProbeStatus : latestLog;

  useEffect(() => {
    if (!isBuilding) {
      return;
    }
    const startMs = Date.now();
    const id = setInterval(() => {
      setBuildElapsedSec(Math.floor((Date.now() - startMs) / 1000));
    }, 1000);
    return () => clearInterval(id);
  }, [isBuilding, instance.instance_id]);

  const displayedElapsedSec = isBuilding ? buildElapsedSec : 0;
  const elapsedLabel = `${String(Math.floor(displayedElapsedSec / 60)).padStart(2, "0")}:${String(
    displayedElapsedSec % 60
  ).padStart(2, "0")}`;

  const frameWidthStyle =
    viewport === "mobile"
      ? { width: "390px", maxWidth: "100%" }
      : viewport === "tablet"
      ? { width: "768px", maxWidth: "100%" }
      : viewport === "custom"
      ? { width: `${customWidthPx}px`, maxWidth: "100%" }
      : { width: "100%" };

  const startEdgeResize = (edge: "left" | "right") => (e: React.MouseEvent) => {
    e.preventDefault();
    if (previewContainerRef.current) {
      const rect = previewContainerRef.current.getBoundingClientRect();
      if (viewport === "full") {
        setCustomWidthPx(Math.max(320, Math.floor(rect.width - 24)));
      } else if (viewport === "tablet") {
        setCustomWidthPx(768);
      } else if (viewport === "mobile") {
        setCustomWidthPx(390);
      }
    }
    setResizingEdge(edge);
  };

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col bg-[#F8FAFC]">
      <div
        ref={previewContainerRef}
        className="relative flex min-h-0 flex-1 flex-col overflow-hidden"
      >
        {resizingEdge && (
          <div className="fixed inset-0 z-50 cursor-ew-resize select-none" />
        )}

        {isRunning ? (
          <div className="flex min-h-0 flex-1 items-stretch justify-center overflow-auto bg-[#F8FAFC]">
            <div
              style={frameWidthStyle}
              className={`relative flex h-full min-w-[200px] transition-[border-color] ${
                viewport !== "full" ? "border-x border-[#E5E7EB]" : ""
              }`}
            >
              {/* Left drag resize handle */}
              <div
                role="separator"
                aria-orientation="vertical"
                onMouseDown={startEdgeResize("left")}
                onDoubleClick={() => setViewport("full")}
                title="Drag to resize preview width · Double-click for Full"
                className={`group flex w-1.5 shrink-0 cursor-ew-resize items-center justify-center transition-colors hover:bg-[#0891B2] ${
                  resizingEdge === "left" ? "bg-[#0891B2]" : "bg-[#E5E7EB]/60"
                }`}
              >
                <span
                  className={`h-8 w-0.5 rounded-full transition-colors ${
                    resizingEdge === "left"
                      ? "bg-[#FFFFFF]"
                      : "bg-[#64748B]/40 group-hover:bg-[#FFFFFF]"
                  }`}
                />
              </div>

              <iframe
                key={`${instance.instance_id}-${reloadNonce}`}
                src={instance.preview_url}
                title={`Preview for ${instance.branch_name}`}
                sandbox="allow-scripts allow-same-origin allow-forms"
                referrerPolicy="no-referrer"
                onLoad={() => {
                  mark("preview-iframe-load");
                  measure("preview-iframe-load", "workspace-mount");
                }}
                className={`h-full min-w-0 flex-1 border-0 bg-[#FFFFFF] ${
                  isDraggingDivider || resizingEdge !== null ? "pointer-events-none" : ""
                }`}
              />

              {/* Right drag resize handle */}
              <div
                role="separator"
                aria-orientation="vertical"
                onMouseDown={startEdgeResize("right")}
                onDoubleClick={() => setViewport("full")}
                title="Drag to resize preview width · Double-click for Full"
                className={`group flex w-1.5 shrink-0 cursor-ew-resize items-center justify-center transition-colors hover:bg-[#0891B2] ${
                  resizingEdge === "right" ? "bg-[#0891B2]" : "bg-[#E5E7EB]/60"
                }`}
              >
                <span
                  className={`h-8 w-0.5 rounded-full transition-colors ${
                    resizingEdge === "right"
                      ? "bg-[#FFFFFF]"
                      : "bg-[#64748B]/40 group-hover:bg-[#FFFFFF]"
                  }`}
                />
              </div>
            </div>
          </div>
        ) : isBuilding ? (
          <div className="flex flex-1 items-center justify-center p-8">
            <article className="w-full max-w-md rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-6">
              <header className="mb-4 flex items-center justify-between border-b border-[#E5E7EB] pb-4">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[#0891B2] animate-pulse" aria-hidden="true" />
                  <h3 className="text-[16px] font-semibold tracking-[-0.01em] text-[#111827]">
                    Building {instance.branch_name}
                  </h3>
                </div>
                <span className="font-mono text-[11px] tabular-nums text-[#64748B]">
                  {elapsedLabel}
                </span>
              </header>
              <ol className="flex flex-col gap-3">
                {PIPELINE_STAGES.map((stage, idx) => {
                  const completed = activeStageIdx > idx;
                  const current = activeStageIdx === idx;
                  return (
                    <li key={stage.key} className="flex items-center justify-between gap-3">
                      <div className="flex min-w-0 items-center gap-3">
                        {completed ? (
                          <CheckCircle2 className="h-4 w-4 shrink-0 text-[#15803D]" aria-hidden="true" />
                        ) : current ? (
                          <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center" aria-hidden="true">
                            <span className="h-2 w-2 rounded-full bg-[#0891B2] animate-pulse" />
                          </span>
                        ) : (
                          <Circle className="h-4 w-4 shrink-0 text-[#CBD5E1]" aria-hidden="true" />
                        )}
                        <span
                          className={`truncate text-[13px] ${
                            current
                              ? "font-medium text-[#111827]"
                              : completed
                              ? "font-normal text-[#111827]"
                              : "font-normal text-[#64748B]"
                          }`}
                        >
                          {stage.key === "cloning" && instance.source_type === "upload"
                            ? "Upload Ready"
                            : stage.label}
                        </span>
                      </div>
                      <span
                        className={`shrink-0 font-mono text-[11px] tabular-nums ${
                          current ? "text-[#0E7490]" : "text-[#64748B]"
                        }`}
                      >
                        {current ? elapsedLabel : completed ? "done" : "—"}
                      </span>
                    </li>
                  );
                })}
              </ol>
              {stageStatusBanner && (
                <div
                  title={stageStatusBanner}
                  className="mt-4 truncate rounded border border-[#E5E7EB] bg-[#F8FAFC] px-2.5 py-1.5 font-mono text-[11px] text-[#64748B]"
                >
                  {stageStatusBanner}
                </div>
              )}
              <div className="mt-3 flex items-center justify-between gap-2 font-mono text-[10.5px] text-[#64748B]">
                <span className="truncate">{instance.preview_url.replace(/^https?:\/\//, "")}</span>
                <span className="shrink-0">{instance.instance_id}</span>
              </div>
            </article>
          </div>
        ) : isFailed ? (
          <div className="flex flex-1 items-center justify-center overflow-y-auto p-4">
            <div className="w-full max-w-lg rounded-lg border border-[#DC2626]/30 bg-[#FFFFFF] p-5">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[#DC2626]" />
                  <h3 className="text-xs font-semibold text-[#DC2626]">
                    Branch Failed: {instance.branch_name}
                  </h3>
                </div>
                <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
                  {(instance.diagnostic?.error_code || instance.error_code) && (
                    <span className="rounded border border-[#DC2626]/40 bg-[#FEF2F2] px-1.5 py-0.5 font-medium text-[#DC2626]">
                      {instance.diagnostic?.error_code || instance.error_code}
                    </span>
                  )}
                  {instance.diagnostic?.failing_stage && (
                    <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[#64748B]">
                      stage: {instance.diagnostic.failing_stage}
                    </span>
                  )}
                </div>
              </div>

              <p className="rounded border border-[#E5E7EB] bg-[#F8FAFC] p-2.5 font-mono text-[11px] text-[#111827]">
                {instance.diagnostic?.summary ||
                  instance.error ||
                  "Check the bottom log drawer filtered to this branch."}
              </p>

              {instance.diagnostic?.suggested_action && (
                <div className="mt-2.5 flex items-start gap-2 rounded border border-[#F59E0B]/40 bg-[#FFFBEB] p-2.5 text-[11px] text-[#92400E]">
                  <Wrench className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#D97706]" />
                  <div>
                    <span className="font-semibold">Suggested action: </span>
                    <span>{instance.diagnostic.suggested_action}</span>
                  </div>
                </div>
              )}

              {instance.diagnostic?.log_tail && instance.diagnostic.log_tail.length > 0 && (
                <pre className="mt-2.5 max-h-32 overflow-y-auto whitespace-pre-wrap break-all rounded border border-[#E5E7EB] bg-[#111827] p-2.5 font-mono text-[10px] leading-relaxed text-[#F8FAFC]">
                  {instance.diagnostic.log_tail.join("\n")}
                </pre>
              )}

              <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={handleCopyDiagnostics}
                  className="inline-flex h-7 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2]"
                >
                  {copiedDiagnostics ? (
                    <Check className="h-3 w-3 text-[#10B981]" />
                  ) : (
                    <Copy className="h-3 w-3 text-[#64748B]" />
                  )}
                  <span>{copiedDiagnostics ? "Copied Diagnostics" : "Copy Diagnostics"}</span>
                </button>
                {onRetryWithOverrides && (
                  <button
                    type="button"
                    onClick={() => onRetryWithOverrides(instance)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490]"
                  >
                    <RotateCcw className="h-3 w-3" />
                    <span>Retry with Overrides</span>
                  </button>
                )}
              </div>
            </div>
          </div>
        ) : (
          <div className="flex flex-1 items-center justify-center p-4">
            <div className="rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] px-5 py-4 text-center text-xs text-[#64748B]">
              Branch <span className="font-mono font-medium text-[#111827]">{instance.branch_name}</span> stopped.
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
