"use client";

import { useEffect, useState } from "react";
import { Check, Copy, Cpu, ExternalLink, HardDrive, Layers, Wrench } from "lucide-react";
import {
  computeTtlProgressPercent,
  extractDetectedStackTags,
  formatDurationMs,
  formatRemaining,
  formatResourceLabel,
  isAtMaxTtlCap,
} from "../lib/workspace-format";
import {
  BranchInstance,
  BuildMode,
  SessionAggregateStatus,
  SupervisorState,
} from "./types";

export interface StackRuntimePopoverProps {
  instance: BranchInstance;
  sessionStatus: SessionAggregateStatus;
  expiresAt: string;
  maxExpiresAt?: string | null;
  createdAt?: string | null;
  extendedCount?: number;
  onExtendSession: () => Promise<void>;
  align?: "left" | "right";
}

const MODE_LABELS: Record<BuildMode, string> = {
  standard: "standard",
  polyglot_supervisor: "supervisord",
  native_dockerfile: "dockerfile",
  static_html: "nginx-static",
  recipe: "recipe",
  nixpacks: "nixpacks",
};

function getServiceDotClass(state: SupervisorState): string {
  switch (state) {
    case "RUNNING":
      return "bg-[#22C55E]";
    case "FATAL":
    case "EXITED":
    case "BACKOFF":
      return "bg-[#DC2626]";
    case "STARTING":
    case "STOPPING":
    case "STOPPED":
    case "UNKNOWN":
    default:
      return "bg-[#0891B2]";
  }
}

export function StackRuntimePopover({
  instance,
  sessionStatus,
  expiresAt,
  maxExpiresAt,
  createdAt,
  extendedCount = 0,
  onExtendSession,
  align = "left",
}: StackRuntimePopoverProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [isExtending, setIsExtending] = useState(false);
  const [copiedPortKey, setCopiedPortKey] = useState<string | null>(null);

  useEffect(() => {
    if (sessionStatus === "stopped") return;
    const id = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(id);
  }, [sessionStatus]);

  const posture = instance.security_posture;
  const runtimeLabel = posture?.runtime ?? "pending";
  const isGvisor = Boolean(posture?.gvisor_enforced && runtimeLabel === "runsc");
  const egressOk = posture ? posture.network_internal && posture.egress_blocked : false;
  const roRootAndCaps = posture ? posture.read_only_rootfs && posture.cap_drop_all : false;

  const resourceLabel = formatResourceLabel(instance.resource_profile, posture);
  const modeLabel = MODE_LABELS[instance.mode] ?? instance.mode;
  const stack = instance.detected_stack;

  const frameworkTags = extractDetectedStackTags(stack);

  const metrics = instance.resource_metrics;
  const timings = instance.timings;

  const secondaryLinks = Object.entries(instance.secondary_urls ?? {});
  const timingParts = [
    instance.source_type !== "upload" && formatDurationMs(timings?.clone_ms)
      ? `clone ${formatDurationMs(timings?.clone_ms)}`
      : null,
    formatDurationMs(timings?.backing_ms) ? `db ${formatDurationMs(timings?.backing_ms)}` : null,
    formatDurationMs(timings?.build_ms) ? `build ${formatDurationMs(timings?.build_ms)}` : null,
    formatDurationMs(timings?.container_start_ms)
      ? `start ${formatDurationMs(timings?.container_start_ms)}`
      : null,
    formatDurationMs(timings?.health_probe_ms)
      ? `probe ${formatDurationMs(timings?.health_probe_ms)}`
      : null,
    formatDurationMs(timings?.total_ms ?? timings?.time_to_running_ms)
      ? `total ${formatDurationMs(timings?.total_ms ?? timings?.time_to_running_ms)}`
      : null,
  ].filter((part): part is string => Boolean(part));

  const idleCountdown = formatRemaining(expiresAt, nowMs);
  const maxCountdown = formatRemaining(maxExpiresAt, nowMs);
  const ttlPct = computeTtlProgressPercent(expiresAt, createdAt, maxExpiresAt, nowMs);
  const atMaxCap = isAtMaxTtlCap(expiresAt, maxExpiresAt);
  const isStopped = sessionStatus === "stopped";

  const handleExtend = async () => {
    setIsExtending(true);
    try {
      await onExtendSession();
    } finally {
      setIsExtending(false);
    }
  };

  const handleCopyPort = (label: string) => {
    try {
      void navigator.clipboard.writeText(label);
      setCopiedPortKey(label);
      setTimeout(() => setCopiedPortKey(null), 1200);
    } catch {
      // Ignore clipboard unavailability
    }
  };

  const portBadges =
    instance.services.length > 0
      ? instance.services.map((svc) => ({
          name: svc.name,
          port: svc.port ?? null,
          state: svc.state,
          title: [
            `${svc.name}: ${svc.state}`,
            svc.pid ? `pid ${svc.pid}` : null,
            svc.uptime ? `uptime ${svc.uptime}` : null,
            svc.detail ?? null,
          ]
            .filter(Boolean)
            .join(" · "),
        }))
      : [
          {
            name: "web",
            port: instance.detected_upstream_port ?? stack?.primary_web_port ?? 3000,
            state: "UNKNOWN" as SupervisorState,
            title: "Primary web port",
          },
        ];

  return (
    <section
      role="dialog"
      aria-label={`Stack and runtime inspector for ${instance.branch_name}`}
      style={{ width: "360px" }}
      className={`absolute top-9 z-40 flex max-w-[calc(100vw-24px)] flex-col gap-4 rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-4 shadow-sm ${
        align === "right" ? "right-0" : "left-0"
      }`}
    >
      {/* Section 1 — Runtime & Isolation */}
      <div className="flex flex-col gap-2">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-[12px] font-medium uppercase tracking-wider text-[#64748B]">
            Runtime &amp; Isolation
          </h2>
          <span className="truncate font-mono text-[10px] text-[#64748B]">
            net:{instance.network_name}
          </span>
        </div>

        <dl className="grid grid-cols-[96px_1fr] items-center gap-x-3 gap-y-2">
          <dt className="text-[12px] text-[#64748B]">Runtime</dt>
          <dd className="flex items-center justify-end gap-2">
            <span
              className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                isGvisor ? "bg-[#22C55E]" : "bg-[#F59E0B]"
              }`}
              aria-hidden="true"
            />
            <span className="font-mono text-[11px] text-[#111827]">
              {isGvisor
                ? "gVisor (runsc)"
                : posture
                ? `Runtime: ${runtimeLabel}`
                : "Runtime: pending"}
            </span>
          </dd>

          <dt className="text-[12px] text-[#64748B]">Isolation</dt>
          <dd className="text-right font-mono text-[11px]">
            {posture ? (
              <span className={egressOk && roRootAndCaps ? "text-[#111827]" : "text-[#DC2626]"}>
                {egressOk ? "Network isolated" : "Egress unverified"} ·{" "}
                {roRootAndCaps ? "Read-only root" : "RW/caps failed"}
              </span>
            ) : (
              <span className="text-[#64748B]">Isolation telemetry pending</span>
            )}
          </dd>

          <dt className="text-[12px] text-[#64748B]">Resources</dt>
          <dd className="text-right font-mono text-[11px] tabular-nums text-[#111827]">
            <div>{resourceLabel}</div>
            {posture && (
              <div className="text-[10px] text-[#64748B]">
                cap_drop=ALL · swap=0 · pids={posture.pids_limit}
              </div>
            )}
            {metrics && (
              <div className="mt-0.5 flex flex-wrap items-center justify-end gap-2 text-[10px] text-[#64748B]">
                <span className="inline-flex items-center gap-0.5">
                  <Cpu className="h-2.5 w-2.5 text-[#0891B2]" />
                  CPU {metrics.cpu_percent.toFixed(1)}%
                </span>
                <span className="inline-flex items-center gap-0.5">
                  <HardDrive className="h-2.5 w-2.5 text-[#0891B2]" />
                  RAM {metrics.memory_used_mb.toFixed(0)}/{metrics.memory_limit_mb.toFixed(0)}MB (
                  {metrics.memory_percent.toFixed(0)}%)
                </span>
                {metrics.oom_killed && (
                  <span className="rounded bg-[#FEF2F2] px-1 text-[#DC2626]">OOMKILLED</span>
                )}
              </div>
            )}
          </dd>

          <dt className="text-[12px] text-[#64748B]">Build mode</dt>
          <dd className="flex flex-wrap items-center justify-end gap-1 font-mono text-[11px]">
            {stack?.has_node && stack.preview_mode && (
              <span
                className={`rounded-[4px] px-1.5 py-0.5 ${
                  stack.preview_mode === "fast"
                    ? "bg-[#ECFEFF] text-[#0E7490]"
                    : "border border-[#E5E7EB] bg-[#F8FAFC] text-[#64748B]"
                }`}
              >
                {stack.preview_mode === "fast" ? "fast-preview" : "prod-build"}
              </span>
            )}
            <span className="rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[#111827]">
              {modeLabel}
            </span>
            {instance.effective_config_source && (
              <span className="text-[#64748B]">cfg:{instance.effective_config_source}</span>
            )}
            {timings?.build_cache_hit && (
              <span className="rounded-[4px] bg-[#ECFEFF] px-1.5 py-0.5 text-[#0E7490]">
                cache-hit
              </span>
            )}
            {timings?.build_deduped && (
              <span className="rounded-[4px] bg-[#ECFEFF] px-1.5 py-0.5 text-[#0E7490]">
                deduped
              </span>
            )}
            {timings?.clone_cache_hit && (
              <span className="rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[#111827]">
                mirror-clone
              </span>
            )}
            {timings?.registry_cache_hit && (
              <span className="rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[#111827]">
                registry-cache
              </span>
            )}
          </dd>
        </dl>
      </div>

      <div className="border-t border-[#E5E7EB]" aria-hidden="true" />

      {/* Section 2 — Detected Stack & Services */}
      <div className="flex flex-col gap-3">
        <h2 className="text-[12px] font-medium uppercase tracking-wider text-[#64748B]">
          Detected Stack &amp; Services
        </h2>

        <div className="flex flex-col gap-2">
          {frameworkTags.length > 0 && (
            <div className="flex items-center justify-between gap-2">
              <span className="shrink-0 text-[12px] text-[#64748B]">Frameworks</span>
              <div className="flex flex-wrap items-center justify-end gap-1">
                {frameworkTags.map((tag) => (
                  <span
                    key={tag}
                    className="inline-flex items-center gap-1 rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 text-[12px] font-medium text-[#111827]"
                  >
                    <Layers className="h-3 w-3 text-[#64748B]" aria-hidden="true" />
                    <span>{tag}</span>
                  </span>
                ))}
              </div>
            </div>
          )}

          {(instance.backing_services ?? []).length > 0 && (
            <div className="flex items-center justify-between gap-2">
              <span className="shrink-0 text-[12px] text-[#64748B]">Backing services</span>
              <div className="flex flex-wrap items-center justify-end gap-1">
                {(instance.backing_services ?? []).map((svc) => {
                  const health = instance.backing_service_status?.find((b) => b.kind === svc);
                  const ready = health ? health.ready : true;
                  return (
                    <span
                      key={svc}
                      title={health?.detail || `${svc} sidecar`}
                      className="inline-flex items-center gap-1 rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 font-mono text-[11px] text-[#111827]"
                    >
                      <span
                        className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                          ready ? "bg-[#22C55E]" : "bg-[#F59E0B]"
                        }`}
                        aria-hidden="true"
                      />
                      <span>{svc}</span>
                    </span>
                  );
                })}
              </div>
            </div>
          )}

          <div className="flex items-center justify-between gap-2">
            <span className="shrink-0 text-[12px] text-[#64748B]">Exposed ports</span>
            <div className="flex flex-wrap items-center justify-end gap-1">
              {portBadges.map((item) => {
                const text = item.port ? `${item.name} :${item.port}` : item.name;
                return (
                  <button
                    key={text}
                    type="button"
                    onClick={() => handleCopyPort(text)}
                    title={item.title}
                    className="inline-flex items-center gap-1 rounded-[4px] border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 font-mono text-[11px] tabular-nums text-[#111827] transition-colors hover:border-[#CBD5E1]"
                  >
                    <span
                      className={`h-1.5 w-1.5 shrink-0 rounded-full ${getServiceDotClass(item.state)}`}
                      aria-hidden="true"
                    />
                    <span>{text}</span>
                    {copiedPortKey === text ? (
                      <Check className="h-3 w-3 text-[#22C55E]" aria-hidden="true" />
                    ) : (
                      <Copy className="h-3 w-3 text-[#64748B]" aria-hidden="true" />
                    )}
                  </button>
                );
              })}

              {secondaryLinks.map(([key, url]) => (
                <a
                  key={key}
                  href={url.startsWith("ws://") ? url.replace(/^ws:/, "http:") : url}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={`${key}: ${url}`}
                  className="inline-flex items-center gap-1 rounded-[4px] border border-[#E5E7EB] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[11px] text-[#0E7490] hover:border-[#0891B2]"
                >
                  <span>{key}</span>
                  <ExternalLink className="h-2.5 w-2.5" aria-hidden="true" />
                </a>
              ))}
            </div>
          </div>

          {instance.auto_heals && instance.auto_heals.length > 0 && (
            <div
              role="note"
              className="rounded-md border border-[#FDE68A] bg-[#FFFBEB] px-2.5 py-2 text-[11px] text-[#92400E]"
            >
              <div className="mb-1 flex items-center gap-1.5 font-medium">
                <Wrench className="h-3 w-3 shrink-0 text-[#D97706]" aria-hidden="true" />
                <span>Auto-heal applied</span>
              </div>
              <ul className="space-y-0.5 font-mono text-[10.5px]">
                {instance.auto_heals.map((heal, idx) => (
                  <li key={`${idx}-${heal}`}>{heal}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </div>

      <div className="border-t border-[#E5E7EB]" aria-hidden="true" />

      {/* Section 3 — Timing & Lifecycle */}
      <div className="flex flex-col gap-2">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-[12px] font-medium uppercase tracking-wider text-[#64748B]">
            Timing &amp; Lifecycle
          </h2>
          {extendedCount > 0 && (
            <span className="font-mono text-[10px] text-[#0E7490]">+{extendedCount} ext</span>
          )}
        </div>

        <div className="font-mono text-[11px] tabular-nums text-[#111827]">
          {timingParts.length > 0 ? timingParts.join(" · ") : "Timing telemetry pending"}
        </div>

        <div className="flex flex-col gap-2">
          <div className="flex items-center justify-between gap-2">
            <span className="font-mono text-[11px] tabular-nums text-[#64748B]">
              {isStopped ? "00:00" : idleCountdown} remaining
              {maxExpiresAt ? ` · max ${isStopped ? "00:00" : maxCountdown}` : ""}
            </span>
            <button
              type="button"
              onClick={() => void handleExtend()}
              disabled={isStopped || isExtending || atMaxCap}
              title={
                atMaxCap
                  ? "Session has reached maximum lifetime ceiling"
                  : "Extend idle sandbox TTL by +15 minutes"
              }
              className="inline-flex h-5 items-center rounded-[4px] border border-[#E5E7EB] bg-[#ECFEFF] px-2 font-mono text-[11px] text-[#0E7490] transition-colors hover:border-[#0891B2] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F8FAFC] disabled:text-[#64748B]"
            >
              {isExtending ? "..." : "+15m"}
            </button>
          </div>
          <div
            className="w-full overflow-hidden rounded-full bg-[#F1F5F9]"
            style={{ height: "3px" }}
            role="progressbar"
            aria-valuenow={isStopped ? 0 : ttlPct}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label="Idle TTL remaining"
          >
            <div
              className="rounded-full bg-[#0891B2] transition-all duration-500"
              style={{ width: `${isStopped ? 0 : ttlPct}%`, height: "3px" }}
            />
          </div>
        </div>
      </div>
    </section>
  );
}

export const RuntimeInspectorPopover = StackRuntimePopover;
