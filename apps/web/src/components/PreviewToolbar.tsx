"use client";

import dynamic from "next/dynamic";
import { useRef, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronUp,
  Code2,
  Columns2,
  Copy,
  ExternalLink,
  Eye,
  GitBranch,
  Layers,
  RefreshCw,
  RotateCw,
} from "lucide-react";
import { useDismissible } from "../hooks/useDismissible";
import { ViewportMode, extractDetectedStackTags } from "../lib/workspace-format";
const StackRuntimePopover = dynamic(
  () => import("./StackRuntimePopover").then((mod) => mod.StackRuntimePopover),
  { ssr: false, loading: () => null }
);
import { ViewportSwitcher } from "./ViewportSwitcher";
import {
  BranchInstance,
  BranchStatus,
  GitStatusResponse,
  IdeLayoutMode,
  SandboxSession,
} from "./types";

interface PreviewToolbarProps {
  session: SandboxSession;
  instances: BranchInstance[];
  viewport: ViewportMode;
  customWidthPx?: number;
  onViewportChange: (mode: ViewportMode) => void;
  onReloadBranch: (branchSlug: string) => void;
  onRestartBranch: (branchSlug: string) => Promise<void>;
  restartingByBranch: Record<string, boolean>;
  onExtendSession: () => Promise<void>;
  splitPercent?: number;
  splitOrientation?: "horizontal" | "vertical";
  gitStatus?: GitStatusResponse | null;
  isPersistentProject?: boolean;
  ideMode?: IdeLayoutMode;
  onIdeModeChange?: (mode: IdeLayoutMode) => void;
}

function getInspectorStatusDot(instance: BranchInstance): {
  dotClass: string;
  label: string;
} {
  if (instance.status === "failed") {
    return { dotClass: "bg-[#DC2626]", label: "Failed" };
  }
  const posture = instance.security_posture;
  if (posture) {
    if (!posture.network_internal || !posture.egress_blocked || !posture.read_only_rootfs || !posture.cap_drop_all) {
      return { dotClass: "bg-[#DC2626]", label: "Isolation warning" };
    }
    if (posture.gvisor_enforced && posture.runtime === "runsc") {
      if (instance.auto_heals && instance.auto_heals.length > 0) {
        return { dotClass: "bg-[#F59E0B]", label: "Auto-healed" };
      }
      return { dotClass: "bg-[#22C55E]", label: "gVisor healthy" };
    }
    return { dotClass: "bg-[#F59E0B]", label: "Non-gVisor runtime" };
  }
  if (instance.auto_heals && instance.auto_heals.length > 0) {
    return { dotClass: "bg-[#F59E0B]", label: "Auto-healed" };
  }
  if (instance.status === "running") {
    return { dotClass: "bg-[#22C55E]", label: "Healthy" };
  }
  return { dotClass: "bg-[#F59E0B]", label: "Pending" };
}

function getPaneStatusPill(status: BranchStatus): {
  pillClass: string;
  dotClass: string;
  textClass: string;
  label: string;
} {
  switch (status) {
    case "running":
      return {
        pillClass: "bg-[#FFFFFF] border-[#E5E7EB]",
        dotClass: "bg-[#22C55E]",
        textClass: "text-[#15803D]",
        label: "Live",
      };
    case "failed":
      return {
        pillClass: "bg-[#FEF2F2] border-[#FECACA]",
        dotClass: "bg-[#DC2626]",
        textClass: "text-[#DC2626]",
        label: "Failed",
      };
    case "stopped":
      return {
        pillClass: "bg-[#F8FAFC] border-[#E5E7EB]",
        dotClass: "bg-[#CBD5E1]",
        textClass: "text-[#64748B]",
        label: "Stopped",
      };
    case "queued":
    case "cloning":
    case "building":
    case "starting":
    default:
      return {
        pillClass: "bg-[#ECFEFF] border-[#E5E7EB]",
        dotClass: "bg-[#0891B2] animate-pulse",
        textClass: "text-[#0E7490]",
        label: "Building",
      };
  }
}

function buildStackSummary(instance: BranchInstance): string {
  const stack = instance.detected_stack;
  const tags = extractDetectedStackTags(stack);
  const svcCount = instance.services.length || stack?.services?.length || 0;
  const svcSuffix = svcCount > 0 ? `${svcCount} ${svcCount === 1 ? "service" : "services"}` : "";
  const parts: string[] = [];
  if (tags.length > 0) {
    parts.push(...tags.slice(0, 2));
    if (tags.length > 2) {
      parts.push(`+${tags.length - 2}`);
    }
    if (svcSuffix) {
      parts.push(svcSuffix);
    }
  } else if (svcSuffix) {
    parts.push("Inspect runtime", svcSuffix);
  } else {
    parts.push("Inspect runtime");
  }
  return parts.join(" · ");
}

function getPrimaryPortInfo(instance: BranchInstance): {
  label: string;
  allPorts: Array<{ name: string; port: number }>;
  secondaryLinks: Array<[string, string]>;
} {
  const withPorts = instance.services.filter(
    (s): s is typeof s & { port: number } => typeof s.port === "number" && s.port > 0
  );
  const primarySvc = withPorts.find((s) => s.is_primary_web) ?? withPorts[0];
  const fallbackPort =
    instance.detected_upstream_port ?? instance.detected_stack?.primary_web_port ?? 3000;
  const primaryName = primarySvc?.name ?? "web";
  const primaryPort = primarySvc?.port ?? fallbackPort;
  const allPorts =
    withPorts.length > 0
      ? withPorts.map((s) => ({ name: s.name, port: s.port }))
      : [{ name: primaryName, port: primaryPort }];
  const secondaryLinks = Object.entries(instance.secondary_urls ?? {});
  return {
    label: `${primaryName} :${primaryPort}`,
    allPorts,
    secondaryLinks,
  };
}

function formatDisplayUrl(rawUrl: string): string {
  return rawUrl.replace(/^https?:\/\//, "");
}

function SingleBranchToolbar({
  session,
  instance,
  viewport,
  customWidthPx,
  onViewportChange,
  onReloadBranch,
  onRestartBranch,
  isRestarting,
  onExtendSession,
  gitStatus = null,
  isPersistentProject = false,
  ideMode = "preview",
  onIdeModeChange,
}: {
  session: SandboxSession;
  instance: BranchInstance;
  viewport: ViewportMode;
  customWidthPx?: number;
  onViewportChange: (mode: ViewportMode) => void;
  onReloadBranch: (branchSlug: string) => void;
  onRestartBranch: (branchSlug: string) => Promise<void>;
  isRestarting: boolean;
  onExtendSession: () => Promise<void>;
  gitStatus?: GitStatusResponse | null;
  isPersistentProject?: boolean;
  ideMode?: IdeLayoutMode;
  onIdeModeChange?: (mode: IdeLayoutMode) => void;
}) {
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [portsOpen, setPortsOpen] = useState(false);
  const [copiedUrl, setCopiedUrl] = useState(false);

  const inspectorRef = useRef<HTMLDivElement | null>(null);
  const portsRef = useRef<HTMLDivElement | null>(null);

  useDismissible(inspectorOpen, () => setInspectorOpen(false), inspectorRef);
  useDismissible(portsOpen, () => setPortsOpen(false), portsRef);

  const dotInfo = getInspectorStatusDot(instance);
  const stackSummary = buildStackSummary(instance);
  const portInfo = getPrimaryPortInfo(instance);
  const hasMultiplePorts = portInfo.allPorts.length > 1 || portInfo.secondaryLinks.length > 0;
  const isRunning = instance.status === "running";
  const isBuilding =
    instance.status !== "running" &&
    instance.status !== "failed" &&
    instance.status !== "stopped";

  const handleCopyUrl = () => {
    try {
      void navigator.clipboard.writeText(instance.preview_url);
      setCopiedUrl(true);
      setTimeout(() => setCopiedUrl(false), 1500);
    } catch {
      // Ignore clipboard errors
    }
  };

  const isUploadSession =
    session.source_type === "upload" || session.repo_url.startsWith("upload://");

  return (
    <div className="relative grid h-10 w-full shrink-0 grid-cols-[auto_1fr_auto] items-center gap-4 border-b border-[#E5E7EB] bg-[#F8FAFC] px-4">
      {/* Left — @hash (git only), Stack & Runtime inspector pill, compact port text */}
      <div className="flex min-w-0 items-center gap-3">
        {isUploadSession ? (
          session.upload_file_count ? (
            <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-[#64748B] sm:inline">
              {session.upload_file_count} files
            </span>
          ) : null
        ) : (
          instance.commit_sha && (
            <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-[#64748B] sm:inline">
              @{instance.commit_sha.slice(0, 7)}
            </span>
          )
        )}

        <div ref={inspectorRef} className="relative min-w-0 shrink-0">
          <button
            type="button"
            onClick={() => {
              setPortsOpen(false);
              setInspectorOpen((v) => !v);
            }}
            aria-expanded={inspectorOpen}
            aria-haspopup="dialog"
            title="Inspect Stack, Isolation & Timings"
            className={`inline-flex h-6 max-w-[260px] shrink-0 items-center gap-2 rounded-md border px-2 transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
              inspectorOpen
                ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                : "border-[#E5E7EB] bg-[#FFFFFF] text-[#111827] hover:border-[#CBD5E1]"
            }`}
          >
            <span className={`h-2 w-2 shrink-0 rounded-full ${dotInfo.dotClass}`} aria-hidden="true" />
            <span className="truncate text-[12px] font-medium">{stackSummary}</span>
            {inspectorOpen ? (
              <ChevronUp className="h-3.5 w-3.5 shrink-0 text-[#0E7490]" aria-hidden="true" />
            ) : (
              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[#64748B]" aria-hidden="true" />
            )}
          </button>

          {inspectorOpen && (
            <StackRuntimePopover
              instance={instance}
              sessionStatus={session.status}
              expiresAt={session.expires_at}
              maxExpiresAt={session.max_expires_at}
              createdAt={session.created_at}
              extendedCount={session.extended_count}
              onExtendSession={onExtendSession}
              align="left"
            />
          )}
        </div>

        {!isUploadSession && (gitStatus || isPersistentProject) && (
          <span
            title="Run git commit and git push directly in the Terminal drawer using your GitHub credentials"
            className={`hidden h-6 shrink-0 items-center gap-1 rounded-md border px-2 font-mono text-[11px] xl:inline-flex ${
              gitStatus?.dirty
                ? "border-[#A5F3FC] bg-[#ECFEFF] text-[#0E7490]"
                : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B]"
            }`}
          >
            <GitBranch className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span>
              {gitStatus
                ? gitStatus.dirty
                  ? `${gitStatus.branch || instance.branch_name} · ${
                      gitStatus.modified_count +
                      gitStatus.untracked_count +
                      gitStatus.staged_count
                    } modified`
                  : `${gitStatus.branch || instance.branch_name} · clean`
                : `${instance.branch_name} · git ready`}
            </span>
          </span>
        )}

        <div ref={portsRef} className="relative hidden shrink-0 md:block">
          {hasMultiplePorts ? (
            <>
              <button
                type="button"
                onClick={() => {
                  setInspectorOpen(false);
                  setPortsOpen((v) => !v);
                }}
                aria-expanded={portsOpen}
                aria-haspopup="menu"
                title="View exposed ports and secondary URLs"
                className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[11px] tabular-nums transition-colors ${
                  portsOpen
                    ? "bg-[#ECFEFF] text-[#0E7490]"
                    : "text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
                }`}
              >
                <span>{portInfo.label}</span>
                <ChevronDown className="h-3 w-3" />
              </button>

              {portsOpen && (
                <div
                  role="menu"
                  aria-label="Exposed ports and routes"
                  className="absolute left-0 top-full z-50 mt-1.5 w-56 rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-2 shadow-sm"
                >
                  <div className="mb-1 px-1.5 text-[10px] font-medium uppercase tracking-wider text-[#64748B]">
                    Exposed Ports
                  </div>
                  <div className="space-y-1">
                    {portInfo.allPorts.map((item) => (
                      <div
                        key={`${item.name}-${item.port}`}
                        className="flex items-center justify-between rounded px-1.5 py-1 font-mono text-[11px] text-[#111827]"
                      >
                        <span>{item.name}</span>
                        <span className="text-[#64748B]">:{item.port}</span>
                      </div>
                    ))}
                  </div>
                  {portInfo.secondaryLinks.length > 0 && (
                    <div className="mt-1.5 border-t border-[#E5E7EB] pt-1.5">
                      {portInfo.secondaryLinks.map(([key, url]) => (
                        <a
                          key={key}
                          href={url.startsWith("ws://") ? url.replace(/^ws:/, "http:") : url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="flex items-center justify-between rounded px-1.5 py-1 font-mono text-[11px] text-[#0E7490] hover:bg-[#ECFEFF]"
                        >
                          <span>{key}</span>
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </>
          ) : (
            <span className="font-mono text-[11px] tabular-nums text-[#64748B]">
              {portInfo.label}
            </span>
          )}
        </div>
      </div>

      {/* Center — Browser-Style Preview URL Bar */}
      <div className="flex min-w-0 justify-center">
        <div className="flex h-7 w-full max-w-[440px] min-w-0 items-center justify-between gap-2 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2">
          <span
            title={instance.preview_url}
            className="min-w-0 truncate font-mono text-[11px] text-[#64748B]"
          >
            {formatDisplayUrl(instance.preview_url)}
          </span>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              onClick={handleCopyUrl}
              aria-label="Copy preview URL"
              title={copiedUrl ? "Copied preview URL" : `Copy ${instance.preview_url}`}
              className="inline-flex h-5 w-5 items-center justify-center rounded text-[#64748B] transition-colors duration-100 hover:bg-[#F1F5F9] hover:text-[#111827] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2]"
            >
              {copiedUrl ? (
                <Check className="h-3 w-3 text-[#22C55E]" />
              ) : (
                <Copy className="h-3 w-3" />
              )}
            </button>
            <a
              href={instance.preview_url}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => {
                if (!isRunning) e.preventDefault();
              }}
              aria-label="Open preview in new tab"
              aria-disabled={!isRunning}
              title={isRunning ? `Open ${instance.preview_url}` : "Sandbox must be running to open externally"}
              className={`inline-flex h-5 w-5 items-center justify-center rounded transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
                isRunning
                  ? "text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
                  : "cursor-not-allowed text-[#CBD5E1]"
              }`}
            >
              <ExternalLink className="h-3 w-3" />
            </a>
          </div>
        </div>
      </div>

      {/* Right — IDE Mode Switcher + Preview Controls */}
      <div className="flex shrink-0 items-center justify-end gap-2">
        {isPersistentProject && onIdeModeChange && (
          <div
            role="group"
            aria-label="Workspace layout mode"
            className="inline-flex h-7 items-center rounded-md border border-[#E5E7EB] bg-[#F1F5F9] p-0.5"
          >
            {(
              [
                { mode: "preview" as const, label: "Preview", Icon: Eye },
                { mode: "split" as const, label: "Split", Icon: Columns2 },
                { mode: "code" as const, label: "Code", Icon: Code2 },
              ] as const
            ).map(({ mode, label, Icon }) => {
              const active = ideMode === mode;
              return (
                <button
                  key={mode}
                  type="button"
                  onClick={() => onIdeModeChange(mode)}
                  aria-pressed={active}
                  className={`inline-flex h-[22px] items-center gap-1 rounded-[4px] px-2 text-[11px] font-medium transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
                    active
                      ? "bg-[#FFFFFF] text-[#0E7490] shadow-[0_1px_1px_rgba(15,23,42,0.06)]"
                      : "text-[#64748B] hover:text-[#111827]"
                  }`}
                >
                  <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span>{label}</span>
                </button>
              );
            })}
          </div>
        )}

        {ideMode !== "code" && (
          <ViewportSwitcher
            viewport={viewport}
            customWidthPx={customWidthPx}
            onChange={onViewportChange}
          />
        )}

        <button
          type="button"
          onClick={() => onReloadBranch(instance.branch_slug)}
          disabled={!isRunning}
          aria-label="Reload preview iframe"
          title="Reload preview"
          className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] transition-colors duration-100 hover:border-[#CBD5E1] hover:text-[#111827] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F8FAFC] disabled:text-[#CBD5E1]"
        >
          <RotateCw className="h-3.5 w-3.5" />
        </button>

        <button
          type="button"
          onClick={() => void onRestartBranch(instance.branch_slug)}
          disabled={(instance.status !== "running" && instance.status !== "failed") || isRestarting || isBuilding}
          aria-label="Restart branch container"
          title="Restart container"
          className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] transition-colors duration-100 hover:border-[#CBD5E1] hover:text-[#111827] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F8FAFC] disabled:text-[#CBD5E1]"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRestarting ? "animate-spin text-[#0891B2]" : ""}`} />
        </button>
      </div>
    </div>
  );
}

function CompareSubHeader({
  session,
  instance,
  alignRightPopover,
  onReloadBranch,
  onRestartBranch,
  isRestarting,
  onExtendSession,
  widthBasisPercent,
  showLeftDivider,
}: {
  session: SandboxSession;
  instance: BranchInstance;
  alignRightPopover: boolean;
  onReloadBranch: (branchSlug: string) => void;
  onRestartBranch: (branchSlug: string) => Promise<void>;
  isRestarting: boolean;
  onExtendSession: () => Promise<void>;
  widthBasisPercent?: number;
  showLeftDivider: boolean;
}) {
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [copiedUrl, setCopiedUrl] = useState(false);
  const inspectorRef = useRef<HTMLDivElement | null>(null);

  useDismissible(inspectorOpen, () => setInspectorOpen(false), inspectorRef);

  const isUploadSession =
    session.source_type === "upload" || session.repo_url.startsWith("upload://");
  const paneStatus = getPaneStatusPill(instance.status);
  const isRunning = instance.status === "running";
  const isBuilding =
    instance.status !== "running" &&
    instance.status !== "failed" &&
    instance.status !== "stopped";

  const handleCopyUrl = () => {
    try {
      void navigator.clipboard.writeText(instance.preview_url);
      setCopiedUrl(true);
      setTimeout(() => setCopiedUrl(false), 1500);
    } catch {
      // Ignore clipboard errors
    }
  };

  return (
    <div
      style={
        widthBasisPercent !== undefined
          ? { flexBasis: `${widthBasisPercent}%`, flexGrow: 0, flexShrink: 0 }
          : undefined
      }
      className={`flex h-full min-w-0 items-center justify-between gap-3 px-4 ${
        widthBasisPercent === undefined ? "flex-1" : ""
      } ${showLeftDivider ? "border-l border-[#E5E7EB]" : ""}`}
    >
      <div className="flex min-w-0 shrink-0 items-center gap-2">
        <span className="max-w-[110px] truncate font-mono text-[12px] font-medium text-[#111827]">
          {instance.branch_name}
        </span>
        {!isUploadSession && instance.commit_sha && (
          <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-[#64748B] sm:inline">
            @{instance.commit_sha.slice(0, 7)}
          </span>
        )}
        <span
          className={`inline-flex h-5 shrink-0 items-center gap-1 rounded-[4px] border px-2 ${paneStatus.pillClass}`}
        >
          <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${paneStatus.dotClass}`} aria-hidden="true" />
          <span className={`text-[11px] font-medium ${paneStatus.textClass}`}>
            {paneStatus.label}
          </span>
        </span>

        <div ref={inspectorRef} className="relative shrink-0">
          <button
            type="button"
            onClick={() => setInspectorOpen((v) => !v)}
            aria-label={`Inspect ${instance.branch_name} stack and runtime`}
            aria-expanded={inspectorOpen}
            aria-haspopup="dialog"
            title={`Stack & Runtime Inspector for ${instance.branch_name}`}
            className={`inline-flex h-6 w-6 items-center justify-center rounded-md border transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
              inspectorOpen
                ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] hover:border-[#CBD5E1] hover:text-[#111827]"
            }`}
          >
            <Layers className="h-3.5 w-3.5" aria-hidden="true" />
          </button>

          {inspectorOpen && (
            <StackRuntimePopover
              instance={instance}
              sessionStatus={session.status}
              expiresAt={session.expires_at}
              maxExpiresAt={session.max_expires_at}
              createdAt={session.created_at}
              extendedCount={session.extended_count}
              onExtendSession={onExtendSession}
              align={alignRightPopover ? "right" : "left"}
            />
          )}
        </div>
      </div>

      {/* Slim URL bar */}
      <div className="flex h-6 min-w-0 max-w-xs flex-1 items-center justify-between gap-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2">
        <span
          title={instance.preview_url}
          className="min-w-0 truncate font-mono text-[11px] text-[#64748B]"
        >
          {formatDisplayUrl(instance.preview_url)}
        </span>
        <div className="flex shrink-0 items-center gap-1">
          <button
            type="button"
            onClick={handleCopyUrl}
            aria-label={`Copy ${instance.branch_name} preview URL`}
            title={copiedUrl ? "Copied URL" : `Copy ${instance.preview_url}`}
            className="inline-flex h-4 w-4 items-center justify-center rounded text-[#64748B] hover:text-[#111827]"
          >
            {copiedUrl ? <Check className="h-3 w-3 text-[#22C55E]" /> : <Copy className="h-3 w-3" />}
          </button>
          <a
            href={instance.preview_url}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(e) => {
              if (!isRunning) e.preventDefault();
            }}
            aria-label={`Open ${instance.branch_name} preview in new tab`}
            aria-disabled={!isRunning}
            title={isRunning ? instance.preview_url : "Sandbox must be running"}
            className={`inline-flex h-4 w-4 items-center justify-center rounded ${
              isRunning
                ? "text-[#64748B] hover:text-[#111827]"
                : "cursor-not-allowed text-[#CBD5E1]"
            }`}
          >
            <ExternalLink className="h-3 w-3" />
          </a>
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-1">
        <button
          type="button"
          onClick={() => onReloadBranch(instance.branch_slug)}
          disabled={!isRunning}
          aria-label={`Reload ${instance.branch_name} preview`}
          title={`Reload ${instance.branch_name} iframe`}
          className="inline-flex h-6 w-6 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] transition-colors hover:border-[#CBD5E1] hover:text-[#111827] disabled:cursor-not-allowed disabled:bg-[#F8FAFC] disabled:text-[#CBD5E1]"
        >
          <RotateCw className="h-3.5 w-3.5" />
        </button>

        <button
          type="button"
          onClick={() => void onRestartBranch(instance.branch_slug)}
          disabled={(instance.status !== "running" && instance.status !== "failed") || isRestarting || isBuilding}
          aria-label={`Restart ${instance.branch_name} container`}
          title={`Restart ${instance.branch_name} container`}
          className="inline-flex h-6 w-6 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] transition-colors hover:border-[#CBD5E1] hover:text-[#111827] disabled:cursor-not-allowed disabled:bg-[#F8FAFC] disabled:text-[#CBD5E1]"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRestarting ? "animate-spin text-[#0891B2]" : ""}`} />
        </button>
      </div>
    </div>
  );
}

export function PreviewToolbar({
  session,
  instances,
  viewport,
  customWidthPx,
  onViewportChange,
  onReloadBranch,
  onRestartBranch,
  restartingByBranch,
  onExtendSession,
  splitPercent = 50,
  splitOrientation = "horizontal",
  gitStatus = null,
  isPersistentProject = false,
  ideMode = "preview",
  onIdeModeChange,
}: PreviewToolbarProps) {
  if (instances.length === 0) {
    return null;
  }

  if (instances.length === 1) {
    const inst = instances[0];
    return (
      <SingleBranchToolbar
        session={session}
        instance={inst}
        viewport={viewport}
        customWidthPx={customWidthPx}
        onViewportChange={onViewportChange}
        onReloadBranch={onReloadBranch}
        onRestartBranch={onRestartBranch}
        isRestarting={Boolean(restartingByBranch[inst.branch_slug])}
        onExtendSession={onExtendSession}
        gitStatus={gitStatus}
        isPersistentProject={isPersistentProject}
        ideMode={ideMode}
        onIdeModeChange={onIdeModeChange}
      />
    );
  }

  const useMatchedBasis = instances.length === 2 && splitOrientation === "horizontal";

  return (
    <div className="flex h-10 w-full shrink-0 items-center border-b border-[#E5E7EB] bg-[#F8FAFC]">
      {instances.map((inst, idx) => (
        <CompareSubHeader
          key={inst.instance_id}
          session={session}
          instance={inst}
          alignRightPopover={idx > 0}
          onReloadBranch={onReloadBranch}
          onRestartBranch={onRestartBranch}
          isRestarting={Boolean(restartingByBranch[inst.branch_slug])}
          onExtendSession={onExtendSession}
          widthBasisPercent={
            useMatchedBasis && idx === 0 ? splitPercent : undefined
          }
          showLeftDivider={idx > 0}
        />
      ))}
    </div>
  );
}
