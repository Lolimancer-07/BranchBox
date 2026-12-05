"use client";

import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  Clock,
  Copy,
  Cpu,
  Database,
  ExternalLink,
  HardDrive,
  Monitor,
  RefreshCw,
  RotateCcw,
  RotateCw,
  Smartphone,
  Tablet,
  Terminal,
  Wrench,
} from "lucide-react";
import { ServiceStatusBar } from "./ServiceStatusBar";
import { BranchInstance, BranchStatus, statusBadgeStyle } from "./types";
import { mark, measure } from "../lib/perf";

interface BranchPreviewPaneProps {
  instance: BranchInstance;
  roleLabel?: string;
  isDraggingDivider: boolean;
  latestLog?: string;
  onRestartBranch: (branchSlug: string) => Promise<void>;
  onOpenTerminal?: (instanceId: string, branchName: string) => void;
  onRetryWithOverrides?: (instance: BranchInstance) => void;
}

function formatDurationMs(ms?: number | null): string | null {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) {
    return null;
  }
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

type ViewportMode = "full" | "tablet" | "mobile" | "custom";

const PIPELINE_STAGES: { key: BranchStatus; label: string }[] = [
  { key: "queued", label: "Queued" },
  { key: "cloning", label: "Shallow Clone" },
  { key: "building", label: "Build Image" },
  { key: "starting", label: "Isolated Net & Health" },
];

export function BranchPreviewPane({
  instance,
  roleLabel,
  isDraggingDivider,
  latestLog,
  onRestartBranch,
  onOpenTerminal,
  onRetryWithOverrides,
}: BranchPreviewPaneProps) {
  const [viewport, setViewport] = useState<ViewportMode>("full");
  const [customWidthPx, setCustomWidthPx] = useState<number>(960);
  const [resizingEdge, setResizingEdge] = useState<"left" | "right" | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [isRestarting, setIsRestarting] = useState(false);
  const [copiedUrl, setCopiedUrl] = useState(false);
  const [copiedDiagnostics, setCopiedDiagnostics] = useState(false);
  const [buildElapsedSec, setBuildElapsedSec] = useState(0);
  const previewContainerRef = useRef<HTMLDivElement | null>(null);

  const handleCopyUrl = () => {
    try {
      void navigator.clipboard.writeText(instance.preview_url);
      setCopiedUrl(true);
      setTimeout(() => setCopiedUrl(false), 1500);
    } catch {
      // Ignore clipboard errors
    }
  };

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
  }, [resizingEdge]);

  const isRunning = instance.status === "running";
  const isFailed = instance.status === "failed";
  const isStopped = instance.status === "stopped";
  const isBuilding = !isRunning && !isFailed && !isStopped;
  const activeStageIdx = PIPELINE_STAGES.findIndex((s) => s.key === instance.status);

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

  const handleRestartClick = async () => {
    setIsRestarting(true);
    try {
      await onRestartBranch(instance.branch_slug);
      setReloadNonce((n) => n + 1);
    } finally {
      setIsRestarting(false);
    }
  };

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
    <div className="flex min-h-0 min-w-0 flex-1 flex-col bg-[#F4F4F5]">
      {/* Per-branch toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-2">
        <div className="flex min-w-0 items-center gap-1.5">
          {roleLabel && (
            <span className="rounded bg-[#18181B] px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase text-[#FFFFFF]">
              {roleLabel}
            </span>
          )}
          <span className="truncate rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 font-mono text-[11px] font-medium text-[#18181B]">
            {instance.branch_name}
          </span>
          {instance.commit_sha && (
            <span className="hidden font-mono text-[10.5px] text-[#52525B] sm:inline">
              @{instance.commit_sha.slice(0, 7)}
            </span>
          )}
          <span
            className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium uppercase ${statusBadgeStyle(
              instance.status
            )}`}
          >
            {instance.status}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {/* Viewport presets */}
          <div className="inline-flex items-center rounded border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
            <button
              type="button"
              onClick={() => setViewport("full")}
              title="Full width"
              className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
                viewport === "full"
                  ? "bg-[#FFFFFF] text-[#0891B2] shadow-sm"
                  : "text-[#52525B] hover:text-[#18181B]"
              }`}
            >
              <Monitor className="h-3 w-3" />
              <span className="hidden xl:inline">Full</span>
            </button>
            <button
              type="button"
              onClick={() => setViewport("tablet")}
              title="768px tablet viewport"
              className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
                viewport === "tablet"
                  ? "bg-[#FFFFFF] text-[#0891B2] shadow-sm"
                  : "text-[#52525B] hover:text-[#18181B]"
              }`}
            >
              <Tablet className="h-3 w-3" />
              <span className="hidden xl:inline">768px</span>
            </button>
            <button
              type="button"
              onClick={() => setViewport("mobile")}
              title="390px mobile viewport"
              className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
                viewport === "mobile"
                  ? "bg-[#FFFFFF] text-[#0891B2] shadow-sm"
                  : "text-[#52525B] hover:text-[#18181B]"
              }`}
            >
              <Smartphone className="h-3 w-3" />
              <span className="hidden xl:inline">390px</span>
            </button>
            {viewport === "custom" && (
              <span
                title="Custom dragged width (click Full or double-click edge handles to reset)"
                className="rounded bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0891B2] shadow-sm"
              >
                {customWidthPx}px
              </span>
            )}
          </div>

          <button
            type="button"
            onClick={() => setReloadNonce((n) => n + 1)}
            disabled={!isRunning}
            title="Reload iframe"
            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
          >
            <RotateCw className="h-3 w-3" />
            <span className="hidden sm:inline">Reload</span>
          </button>

          <button
            type="button"
            onClick={() => void handleRestartClick()}
            disabled={(instance.status !== "running" && instance.status !== "failed") || isRestarting || isBuilding}
            title="Restart branch container or supervisor processes"
            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
          >
            <RefreshCw className={`h-3 w-3 ${isRestarting ? "animate-spin text-[#0891B2]" : ""}`} />
            <span className="hidden sm:inline">{isRestarting ? "Restarting" : "Restart"}</span>
          </button>

          <button
            type="button"
            onClick={() => onOpenTerminal?.(instance.instance_id, instance.branch_name)}
            disabled={!(instance.terminal_available ?? Boolean(instance.container_id)) || !isRunning}
            title="Open interactive Linux terminal for this branch"
            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
          >
            <Terminal className="h-3 w-3 text-[#0891B2]" />
            <span className="hidden sm:inline">Terminal</span>
          </button>

          <button
            type="button"
            onClick={handleCopyUrl}
            title={`Copy ${instance.preview_url}`}
            className="inline-flex h-7 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
          >
            {copiedUrl ? (
              <Check className="h-3 w-3 text-[#10B981]" />
            ) : (
              <Copy className="h-3 w-3 text-[#52525B]" />
            )}
            <span className="hidden lg:inline">{copiedUrl ? "Copied" : "Copy URL"}</span>
          </button>

          <a
            href={instance.preview_url}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(e) => {
              if (!isRunning) e.preventDefault();
            }}
            title={instance.preview_url}
            className={`inline-flex h-7 items-center gap-1 rounded border px-2 text-[11px] font-medium transition-colors ${
              isRunning
                ? "border-[#E4E4E7] bg-[#FFFFFF] text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
                : "cursor-not-allowed border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]/50"
            }`}
          >
            <ExternalLink className="h-3 w-3" />
            <span className="hidden sm:inline">External</span>
          </a>
        </div>
      </div>

      {/* Per-branch ServiceStatusBar */}
      <ServiceStatusBar
        mode={instance.mode}
        resourceProfile={instance.resource_profile}
        securityPosture={instance.security_posture}
        detectedStack={instance.detected_stack}
        services={instance.services}
        secondaryUrls={instance.secondary_urls}
      />

      {/* Per-branch backing services & stage timings strip */}
      {((instance.backing_services && instance.backing_services.length > 0) ||
        instance.effective_config_source ||
        instance.timings) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1 font-mono text-[10px] text-[#52525B]">
          <div className="flex flex-wrap items-center gap-1.5">
            {instance.effective_config_source && (
              <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 text-[#52525B]">
                cfg:{instance.effective_config_source}
              </span>
            )}
            {(instance.backing_services ?? []).map((svc) => {
              const health = instance.backing_service_status?.find((b) => b.kind === svc);
              const ready = health ? health.ready : true;
              return (
                <span
                  key={svc}
                  title={health?.detail || `${svc} sidecar`}
                  className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 ${
                    ready
                      ? "border-[#10B981]/40 bg-[#ECFDF5]/60 text-[#047857]"
                      : "border-[#F59E0B]/40 bg-[#FFFBEB] text-[#92400E]"
                  }`}
                >
                  <Database className="h-2.5 w-2.5" />
                  <span>{svc}</span>
                </span>
              );
            })}
            {instance.timings?.build_cache_hit && (
              <span className="rounded border border-[#0891B2]/40 bg-[#0891B2]/10 px-1.5 py-0.5 text-[#0891B2]">
                cache-hit
              </span>
            )}
            {instance.timings?.build_deduped && (
              <span className="rounded border border-[#0891B2]/40 bg-[#0891B2]/10 px-1.5 py-0.5 text-[#0891B2]">
                deduped
              </span>
            )}
            {instance.timings?.clone_cache_hit && (
              <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 text-[#18181B]">
                mirror-clone
              </span>
            )}
            {instance.timings?.registry_cache_hit && (
              <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 text-[#18181B]">
                registry-cache
              </span>
            )}
          </div>

          {instance.timings && (
            <div className="flex flex-wrap items-center gap-2 text-[#52525B]">
              <Clock className="h-3 w-3 text-[#0891B2]" />
              {formatDurationMs(instance.timings.clone_ms) && (
                <span>clone {formatDurationMs(instance.timings.clone_ms)}</span>
              )}
              {formatDurationMs(instance.timings.backing_ms) && (
                <span>db {formatDurationMs(instance.timings.backing_ms)}</span>
              )}
              {formatDurationMs(instance.timings.build_ms) && (
                <span>build {formatDurationMs(instance.timings.build_ms)}</span>
              )}
              {formatDurationMs(instance.timings.container_start_ms) && (
                <span>start {formatDurationMs(instance.timings.container_start_ms)}</span>
              )}
              {formatDurationMs(instance.timings.health_probe_ms) && (
                <span>probe {formatDurationMs(instance.timings.health_probe_ms)}</span>
              )}
              {formatDurationMs(instance.timings.total_ms ?? instance.timings.time_to_running_ms) && (
                <span className="font-semibold text-[#18181B]">
                  total{" "}
                  {formatDurationMs(
                    instance.timings.total_ms ?? instance.timings.time_to_running_ms
                  )}
                </span>
              )}
            </div>
          )}
        </div>
      )}

      {/* Per-branch live cgroup resource meter */}
      {(instance.resource_metrics || instance.security_posture) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1 font-mono text-[10px] text-[#52525B]">
          <div className="flex flex-wrap items-center gap-3">
            {instance.resource_metrics ? (
              <>
                <span className="inline-flex items-center gap-1 text-[#18181B]">
                  <Cpu className="h-3 w-3 text-[#0891B2]" />
                  <span>CPU {instance.resource_metrics.cpu_percent.toFixed(1)}%</span>
                </span>
                <span className="inline-flex items-center gap-1.5 text-[#18181B]">
                  <HardDrive className="h-3 w-3 text-[#0891B2]" />
                  <span>
                    RAM {instance.resource_metrics.memory_used_mb.toFixed(0)}/
                    {instance.resource_metrics.memory_limit_mb.toFixed(0)}MB (
                    {instance.resource_metrics.memory_percent.toFixed(0)}%)
                  </span>
                  <span className="h-1.5 w-14 overflow-hidden rounded-full bg-[#E4E4E7]">
                    <span
                      className={`block h-full transition-all ${
                        instance.resource_metrics.oom_killed ||
                        instance.resource_metrics.memory_percent >= 85
                          ? "bg-[#DC2626]"
                          : "bg-[#0891B2]"
                      }`}
                      style={{
                        width: `${Math.min(100, Math.max(2, instance.resource_metrics.memory_percent))}%`,
                      }}
                    />
                  </span>
                </span>
                <span className="text-[#52525B]">
                  PIDs {instance.resource_metrics.pids_current}/{instance.resource_metrics.pids_limit}
                </span>
                {instance.resource_metrics.oom_killed && (
                  <span className="inline-flex items-center gap-1 rounded border border-[#DC2626]/40 bg-[#FEF2F2] px-1.5 py-0.5 font-semibold text-[#B91C1C]">
                    <AlertTriangle className="h-2.5 w-2.5" />
                    OOMKILLED
                  </span>
                )}
              </>
            ) : (
              <span>Collecting container stats...</span>
            )}
          </div>
          {instance.security_posture && (
            <span className="text-[9.5px] text-[#52525B]">
              {instance.security_posture.runtime} · internal-net · ro-rootfs
            </span>
          )}
        </div>
      )}

      {/* Preview body */}
      <div
        ref={previewContainerRef}
        className="relative flex min-h-0 flex-1 flex-col overflow-hidden"
      >
        {resizingEdge && (
          <div className="fixed inset-0 z-50 cursor-ew-resize select-none" />
        )}

        {isRunning ? (
          <div className="flex min-h-0 flex-1 items-stretch justify-center overflow-auto bg-[#F4F4F5]">
            <div
              style={frameWidthStyle}
              className={`relative flex h-full min-w-[200px] transition-[border-color] ${
                viewport !== "full" ? "border-x border-[#E4E4E7]" : ""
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
                  resizingEdge === "left" ? "bg-[#0891B2]" : "bg-[#E4E4E7]/60"
                }`}
              >
                <span
                  className={`h-8 w-0.5 rounded-full transition-colors ${
                    resizingEdge === "left"
                      ? "bg-[#FFFFFF]"
                      : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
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
                  resizingEdge === "right" ? "bg-[#0891B2]" : "bg-[#E4E4E7]/60"
                }`}
              >
                <span
                  className={`h-8 w-0.5 rounded-full transition-colors ${
                    resizingEdge === "right"
                      ? "bg-[#FFFFFF]"
                      : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
                  }`}
                />
              </div>
            </div>
          </div>
        ) : isBuilding ? (
          <div className="flex flex-1 items-center justify-center p-4">
            <div className="w-full max-w-sm rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-5">
              <div className="mb-3 flex items-center justify-between gap-2">
                <h3 className="text-xs font-semibold text-[#18181B]">
                  Building {instance.branch_name}
                </h3>
                <div className="flex items-center gap-2 font-mono text-[10.5px]">
                  <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 text-[#52525B]">
                    {elapsedLabel}
                  </span>
                  <span className="text-[#0891B2]">{instance.instance_id}</span>
                </div>
              </div>
              <div className="space-y-2">
                {PIPELINE_STAGES.map((stage, idx) => {
                  const completed = activeStageIdx > idx;
                  const current = activeStageIdx === idx;
                  return (
                    <div
                      key={stage.key}
                      className={`flex items-center justify-between rounded border px-2.5 py-1.5 text-[11px] ${
                        current
                          ? "border-[#0891B2] bg-[#0891B2]/5 text-[#18181B]"
                          : completed
                          ? "border-[#E4E4E7] bg-[#F4F4F5] text-[#18181B]"
                          : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B]"
                      }`}
                    >
                      <div className="flex items-center gap-2">
                        {current ? (
                          <span className="h-2.5 w-2.5 animate-spin rounded-full border-2 border-[#0891B2] border-t-transparent" />
                        ) : completed ? (
                          <span className="h-2 w-2 rounded-full bg-[#0891B2]" />
                        ) : (
                          <span className="h-2 w-2 rounded-full border border-[#52525B]/40" />
                        )}
                        <span className="font-medium">{stage.label}</span>
                      </div>
                      <span className="font-mono text-[10px] uppercase text-[#52525B]">
                        {current ? "active" : completed ? "done" : "pending"}
                      </span>
                    </div>
                  );
                })}
              </div>
              {latestLog && (
                <div
                  title={latestLog}
                  className="mt-2.5 truncate rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-1 font-mono text-[10px] text-[#52525B]"
                >
                  {latestLog}
                </div>
              )}
              <div className="mt-3 space-y-0.5 font-mono text-[10px] text-[#52525B]">
                <div className="truncate">route: {instance.preview_url}</div>
                <div className="truncate">net: {instance.network_name}</div>
              </div>
            </div>
          </div>
        ) : isFailed ? (
          <div className="flex flex-1 items-center justify-center overflow-y-auto p-4">
            <div className="w-full max-w-lg rounded-lg border border-[#DC2626]/30 bg-[#FFFFFF] p-5">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[#DC2626]" />
                  <h3 className="text-xs font-semibold text-[#B91C1C]">
                    Branch Failed: {instance.branch_name}
                  </h3>
                </div>
                <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
                  {(instance.diagnostic?.error_code || instance.error_code) && (
                    <span className="rounded border border-[#DC2626]/40 bg-[#FEF2F2] px-1.5 py-0.5 font-medium text-[#B91C1C]">
                      {instance.diagnostic?.error_code || instance.error_code}
                    </span>
                  )}
                  {instance.diagnostic?.failing_stage && (
                    <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 text-[#52525B]">
                      stage: {instance.diagnostic.failing_stage}
                    </span>
                  )}
                </div>
              </div>

              <p className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2.5 font-mono text-[11px] text-[#18181B]">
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
                <pre className="mt-2.5 max-h-32 overflow-y-auto whitespace-pre-wrap break-all rounded border border-[#E4E4E7] bg-[#18181B] p-2.5 font-mono text-[10px] leading-relaxed text-[#F4F4F5]">
                  {instance.diagnostic.log_tail.join("\n")}
                </pre>
              )}

              <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={handleCopyDiagnostics}
                  className="inline-flex h-7 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
                >
                  {copiedDiagnostics ? (
                    <Check className="h-3 w-3 text-[#10B981]" />
                  ) : (
                    <Copy className="h-3 w-3 text-[#52525B]" />
                  )}
                  <span>{copiedDiagnostics ? "Copied Diagnostics" : "Copy Diagnostics"}</span>
                </button>
                {onRetryWithOverrides && (
                  <button
                    type="button"
                    onClick={() => onRetryWithOverrides(instance)}
                    className="inline-flex h-7 items-center gap-1.5 rounded bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490]"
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
            <div className="rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] px-5 py-4 text-center text-xs text-[#52525B]">
              Branch <span className="font-mono font-medium text-[#18181B]">{instance.branch_name}</span> stopped.
            </div>
          </div>
        )}

        {/* Footer route bar */}
        <div className="flex items-center justify-between border-t border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1 font-mono text-[10px] text-[#52525B]">
          <span className="truncate">{instance.preview_url}</span>
          <span className="ml-2 shrink-0">net: {instance.network_name}</span>
        </div>
      </div>
    </div>
  );
}
