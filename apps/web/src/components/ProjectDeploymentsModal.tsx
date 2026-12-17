"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleStop,
  Copy,
  ExternalLink,
  Globe,
  History,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  Rocket,
  RotateCcw,
  ScrollText,
  Trash2,
  X,
} from "lucide-react";
import { copyTextToClipboard } from "../lib/clipboard";
import {
  addCustomDomain,
  deleteCustomDomain,
  deleteProjectDeployment,
  getDeploymentLogs,
  getDeploymentMetrics,
  getProject,
  getProjectDeployment,
  listCustomDomains,
  restartProjectDeployment,
  rollbackProjectDeployment,
  stopProjectDeployment,
  triggerProjectDeploy,
  updateProject,
  updateProjectDeploymentSettings,
  verifyCustomDomain,
} from "../lib/projects-client";
import ManualDeployConfigForm from "./ManualDeployConfigForm";
import {
  createEmptyManualDraft,
  manualDraftToConfig,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
  type ManualEnvRowDraft,
} from "./ManualDeployPresets";
import type {
  CustomDomainResponse,
  DeploymentLogsResponse,
  DeploymentMetricsResponse,
  SourceMode,
  DeploymentResponse,
  ManualRuntime,
  ProjectResponse,
} from "./types";

interface ProjectDeploymentsModalProps {
  projectId: string;
  projectName: string;
  defaultBranch?: string;
  project?: ProjectResponse | null;
  isOpen: boolean;
  onClose: () => void;
  onDeploymentChanged?: (deployment: DeploymentResponse | null) => void;
  onProjectUpdated?: (project: ProjectResponse) => void;
}

type DeployTab = "releases" | "settings" | "domains" | "observability";

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 MB";
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`;
  return `${mb.toFixed(1)} MB`;
}

function formatUptime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "0s";
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

function DeployStatusPill({ status }: { status: string }) {
  const norm = status.toLowerCase();
  if (norm === "live") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#BBF7D0] bg-[#F0FDF4] px-2 py-0.5 text-[11px] font-medium text-[#15803D]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#16A34A]" />
        Live
      </span>
    );
  }
  if (norm === "building" || norm === "starting" || norm === "pending") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 text-[11px] font-medium text-[#0E7490]">
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#0891B2]" />
        {norm.charAt(0).toUpperCase() + norm.slice(1)}
      </span>
    );
  }
  if (norm === "failed") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#FECACA] bg-[#FEF2F2] px-2 py-0.5 text-[11px] font-medium text-[#DC2626]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#DC2626]" />
        Failed
      </span>
    );
  }
  if (norm === "sleeping") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 text-[11px] font-medium text-[#475569]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#64748B]" />
        Sleeping (Scale-to-Zero)
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 text-[11px] font-medium text-[#475569]">
      <span className="h-1.5 w-1.5 rounded-full bg-[#94A3B8]" />
      Stopped
    </span>
  );
}

export default function ProjectDeploymentsModal({
  projectId,
  projectName,
  defaultBranch = "main",
  project: initialProject = null,
  isOpen,
  onClose,
  onDeploymentChanged,
  onProjectUpdated,
}: ProjectDeploymentsModalProps) {
  const [activeTab, setActiveTab] = useState<DeployTab>("releases");
  const [deployBaseDomain, setDeployBaseDomain] = useState<string>("");
  const [projectState, setProjectState] = useState<ProjectResponse | null>(initialProject);
  const [deployment, setDeployment] = useState<DeploymentResponse | null>(null);
  const [domains, setDomains] = useState<CustomDomainResponse[]>([]);
  const [metrics, setMetrics] = useState<DeploymentMetricsResponse | null>(null);
  const [logs, setLogs] = useState<DeploymentLogsResponse | null>(null);

  const [subdomainInput, setSubdomainInput] = useState<string>("");
  const [branchInput, setBranchInput] = useState<string>(defaultBranch);
  const [runtimeInput, setRuntimeInput] = useState<ManualRuntime>(
    initialProject?.runtime ?? "node20"
  );
  const [sourceModeInput, setSourceModeInput] = useState<SourceMode>(
    initialProject?.source_mode ?? "git"
  );
  const [rootDirInput, setRootDirInput] = useState<string>(
    initialProject?.root_directory ?? "."
  );
  const [installCmdInput, setInstallCmdInput] = useState<string>(
    initialProject?.install_command ?? ""
  );
  const [buildCmdInput, setBuildCmdInput] = useState<string>(
    initialProject?.build_command ?? ""
  );
  const [startCmdInput, setStartCmdInput] = useState<string>(
    initialProject?.start_command ?? ""
  );
  const [outputDirInput, setOutputDirInput] = useState<string>(
    initialProject?.output_directory ?? ""
  );
  const [dockerfilePathInput, setDockerfilePathInput] = useState<string>(
    initialProject?.dockerfile_path ?? "Dockerfile"
  );
  const [appPortInput, setAppPortInput] = useState<number>(
    initialProject?.app_port ?? 3000
  );
  const [healthcheckPathInput, setHealthcheckPathInput] = useState<string>(
    initialProject?.healthcheck_path ?? "/"
  );
  const [envRowsInput, setEnvRowsInput] = useState<ManualEnvRowDraft[]>([]);
  const [manualEdited, setManualEdited] = useState(false);
  const [scaleToZeroInput, setScaleToZeroInput] = useState<boolean>(
    initialProject?.hosting_mode ? initialProject.hosting_mode !== "always_on" : true
  );
  const [idleTimeoutInput, setIdleTimeoutInput] = useState<number>(
    initialProject?.idle_sleep_minutes ? initialProject.idle_sleep_minutes * 60 : 900
  );
  const [newDomainInput, setNewDomainInput] = useState<string>("");

  const [isLoading, setIsLoading] = useState(true);
  const [isDeploying, setIsDeploying] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [verifyingId, setVerifyingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [expandedLogIds, setExpandedLogIds] = useState<Record<string, boolean>>({});

  const copyText = useCallback(async (key: string, val: string) => {
    const ok = await copyTextToClipboard(val);
    if (ok) {
      setCopiedKey(key);
      setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1400);
    }
  }, []);

  const loadAll = useCallback(async () => {
    setIsLoading(true);
    try {
      const [depRes, domRes, projRes] = await Promise.all([
        getProjectDeployment(projectId),
        listCustomDomains(projectId),
        initialProject
          ? Promise.resolve(initialProject)
          : typeof getProject === "function"
          ? Promise.resolve()
              .then(() => getProject(projectId))
              .catch(() => null)
          : Promise.resolve(null),
      ]);
      setDeployBaseDomain(depRes.deploy_base_domain);
      const dep = depRes.deployment ?? null;
      setDeployment(dep);
      if (projRes) {
        setProjectState(projRes);
        setRuntimeInput(projRes.runtime ?? "node20");
        setSourceModeInput(projRes.source_mode ?? "git");
        setRootDirInput(projRes.root_directory ?? ".");
        setInstallCmdInput(projRes.install_command ?? "");
        setBuildCmdInput(projRes.build_command ?? "");
        setStartCmdInput(projRes.start_command ?? "");
        setOutputDirInput(projRes.output_directory ?? "");
        setDockerfilePathInput(projRes.dockerfile_path ?? "Dockerfile");
        setAppPortInput(projRes.app_port ?? 3000);
        setHealthcheckPathInput(projRes.healthcheck_path ?? "/");
        if (projRes.hosting_mode) {
          setScaleToZeroInput(projRes.hosting_mode !== "always_on");
        }
        if (projRes.idle_sleep_minutes) {
          setIdleTimeoutInput(projRes.idle_sleep_minutes * 60);
        }
        setBranchInput((prev) => prev || projRes.default_branch || defaultBranch);
      }
      if (dep) {
        setSubdomainInput((prev) => prev || dep.subdomain);
        if (dep.branch) setBranchInput(dep.branch);
        if (dep.runtime) setRuntimeInput(dep.runtime);
        if (dep.source_mode) setSourceModeInput(dep.source_mode);
        if (dep.root_dir) setRootDirInput(dep.root_dir);
        if (dep.install_cmd !== undefined) setInstallCmdInput(dep.install_cmd ?? "");
        if (dep.build_cmd !== undefined) setBuildCmdInput(dep.build_cmd ?? "");
        if (dep.start_cmd !== undefined) setStartCmdInput(dep.start_cmd ?? "");
        if (dep.output_dir !== undefined) setOutputDirInput(dep.output_dir ?? "");
        if (dep.dockerfile_path) setDockerfilePathInput(dep.dockerfile_path);
        if (dep.app_port) setAppPortInput(dep.app_port);
        if (dep.healthcheck_path) setHealthcheckPathInput(dep.healthcheck_path);
        setScaleToZeroInput(dep.scale_to_zero);
        setIdleTimeoutInput(dep.idle_timeout_seconds);
      }
      setDomains(domRes.domains ?? []);
      onDeploymentChanged?.(dep);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load deployments.");
    } finally {
      setIsLoading(false);
    }
  }, [defaultBranch, initialProject, onDeploymentChanged, projectId]);

  const loadObservability = useCallback(async () => {
    if (!deployment) {
      setMetrics(null);
      setLogs(null);
      return;
    }
    try {
      const [m, l] = await Promise.all([
        getDeploymentMetrics(projectId),
        getDeploymentLogs(projectId, 200),
      ]);
      setMetrics(m);
      setLogs(l);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load runtime telemetry.");
    }
  }, [deployment, projectId]);

  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    const timer = setTimeout(() => {
      if (!cancelled) void loadAll();
    }, 0);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isOpen, loadAll]);

  useEffect(() => {
    if (!isOpen || activeTab !== "observability" || !deployment) return;
    let cancelled = false;
    const kick = setTimeout(() => {
      if (!cancelled) void loadObservability();
    }, 0);
    const timer = setInterval(() => {
      if (!cancelled) void loadObservability();
    }, 5000);
    return () => {
      cancelled = true;
      clearTimeout(kick);
      clearInterval(timer);
    };
  }, [activeTab, deployment, isOpen, loadObservability]);

  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen, onClose]);

  const manualDraft: ManualDeployConfigDraft = useMemo(
    () => ({
      ...createEmptyManualDraft({
        runtime: runtimeInput,
        branch: branchInput.trim() || defaultBranch,
        source_mode: sourceModeInput,
        hosting_mode: scaleToZeroInput ? "scale_to_zero" : "always_on",
        idle_sleep_minutes: Math.max(1, Math.round(idleTimeoutInput / 60)),
        root_directory: rootDirInput || ".",
        install_command: installCmdInput,
        build_command: buildCmdInput,
        start_command: startCmdInput,
        output_directory: outputDirInput || (runtimeInput === "static" ? "dist" : ""),
        dockerfile_path: dockerfilePathInput || "Dockerfile",
        app_port: appPortInput || (runtimeInput === "static" ? 80 : 3000),
        healthcheck_path: healthcheckPathInput || "/",
      }),
      env_rows: envRowsInput,
    }),
    [
      runtimeInput,
      branchInput,
      defaultBranch,
      sourceModeInput,
      scaleToZeroInput,
      idleTimeoutInput,
      rootDirInput,
      installCmdInput,
      buildCmdInput,
      startCmdInput,
      outputDirInput,
      dockerfilePathInput,
      appPortInput,
      healthcheckPathInput,
      envRowsInput,
    ]
  );

  const manualValidationError = useMemo(
    () => validateManualDeployDraft(manualDraft),
    [manualDraft]
  );

  if (!isOpen) return null;

  const handleManualDraftChange = (next: ManualDeployConfigDraft) => {
    setManualEdited(true);
    setRuntimeInput(next.runtime);
    setSourceModeInput(next.source_mode);
    setRootDirInput(next.root_directory);
    setInstallCmdInput(next.install_command);
    setBuildCmdInput(next.build_command);
    setStartCmdInput(next.start_command);
    setOutputDirInput(next.output_directory);
    setDockerfilePathInput(next.dockerfile_path || "Dockerfile");
    const parsedPort = Number(next.app_port);
    if (Number.isInteger(parsedPort) && parsedPort >= 1 && parsedPort <= 65535) {
      setAppPortInput(parsedPort);
    }
    setHealthcheckPathInput(next.healthcheck_path || "/");
    setEnvRowsInput(next.env_rows);
  };

  const handleSaveProjectSettings = async () => {
    if (manualValidationError) {
      setError(manualValidationError);
      return;
    }
    setBusyAction("save-settings");
    setError(null);
    setNotice(null);
    try {
      const manualConfig = manualDraftToConfig(manualDraft);
      const idleSleepMin = Math.max(1, Math.round(idleTimeoutInput / 60));
      const updatedProj = await updateProject(projectId, {
        default_branch: branchInput.trim() || defaultBranch,
        deploy_mode: "manual",
        auto_deploy_on_push: false,
        source_mode: manualConfig.source_mode,
        hosting_mode: scaleToZeroInput ? "scale_to_zero" : "always_on",
        idle_sleep_minutes: idleSleepMin,
        runtime: manualConfig.runtime,
        root_directory: manualConfig.root_directory,
        install_command: manualConfig.install_command ?? "",
        build_command: manualConfig.build_command ?? "",
        start_command: manualConfig.start_command ?? "",
        output_directory: manualConfig.output_directory ?? "",
        dockerfile_path: manualConfig.dockerfile_path ?? "Dockerfile",
        app_port: manualConfig.app_port,
        healthcheck_path: manualConfig.healthcheck_path,
        manual_config: manualConfig,
      });
      setProjectState(updatedProj);
      onProjectUpdated?.(updatedProj);
      setNotice("Saved project build & runtime config.");
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save project settings.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleDeploy = async (fromSettings = false) => {
    if ((fromSettings || manualEdited || !deployment) && manualValidationError) {
      setError(manualValidationError);
      return;
    }
    setIsDeploying(true);
    setError(null);
    setNotice(null);
    try {
      const manualConfig = manualDraftToConfig(manualDraft);
      const idleSleepMin = Math.max(1, Math.round(idleTimeoutInput / 60));
      const dep = await triggerProjectDeploy(projectId, {
        subdomain: subdomainInput || undefined,
        branch: branchInput.trim() || defaultBranch,
        deploy_mode: "manual",
        source_mode: manualConfig.source_mode,
        hosting_mode: scaleToZeroInput ? "scale_to_zero" : "always_on",
        idle_sleep_minutes: idleSleepMin,
        runtime: runtimeInput,
        root_directory: rootDirInput.trim() || ".",
        install_command: installCmdInput.trim() || null,
        build_command: buildCmdInput.trim() || null,
        start_command: startCmdInput.trim() || null,
        output_directory: outputDirInput.trim() || null,
        dockerfile_path: runtimeInput === "dockerfile" ? (dockerfilePathInput.trim() || "Dockerfile") : undefined,
        app_port: appPortInput,
        healthcheck_path: healthcheckPathInput.trim() || "/",
        env_vars: manualConfig.env_vars,
        manual_config: manualValidationError ? undefined : manualConfig,
        auto_deploy_on_push: false,
        scale_to_zero: scaleToZeroInput,
        idle_timeout_seconds: idleTimeoutInput,
      });
      setDeployment(dep);
      setSubdomainInput(dep.subdomain);
      onDeploymentChanged?.(dep);
      setNotice(`Deployment is live at ${dep.url}`);
      await loadAll();
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : "Deployment failed.";
      try {
        await loadAll();
      } catch {
        // Keep primary deployment error banner even if refresh fails
      }
      setError(errMsg);
    } finally {
      setIsDeploying(false);
    }
  };

  const handleStop = async () => {
    setBusyAction("stop");
    setError(null);
    try {
      const dep = await stopProjectDeployment(projectId);
      setDeployment(dep);
      onDeploymentChanged?.(dep);
      setNotice("Deployment stopped.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to stop deployment.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleRestart = async () => {
    setBusyAction("restart");
    setError(null);
    try {
      const dep = await restartProjectDeployment(projectId);
      setDeployment(dep);
      onDeploymentChanged?.(dep);
      setNotice("Deployment restarted and healthy.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to restart deployment.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleDelete = async () => {
    setBusyAction("delete");
    setError(null);
    try {
      await deleteProjectDeployment(projectId, true);
      setDeployment(null);
      setMetrics(null);
      setLogs(null);
      setConfirmDelete(false);
      onDeploymentChanged?.(null);
      setNotice("Deployment deleted.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete deployment.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleRollback = async (releaseId: string, version: number) => {
    setBusyAction(`rollback-${releaseId}`);
    setError(null);
    try {
      const dep = await rollbackProjectDeployment(projectId, releaseId);
      setDeployment(dep);
      onDeploymentChanged?.(dep);
      setNotice(`Rolled back cleanly to v${version}.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Rollback failed.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleUpdateScaleSettings = async (nextScaleToZero: boolean, nextIdleTimeout: number) => {
    setScaleToZeroInput(nextScaleToZero);
    setIdleTimeoutInput(nextIdleTimeout);
    if (!deployment) return;
    setBusyAction("settings");
    setError(null);
    try {
      const dep = await updateProjectDeploymentSettings(projectId, {
        scale_to_zero: nextScaleToZero,
        idle_timeout_seconds: nextIdleTimeout,
      });
      setDeployment(dep);
      onDeploymentChanged?.(dep);
      setNotice(
        dep.scale_to_zero
          ? `Scale-to-zero enabled (idle ${Math.round(dep.idle_timeout_seconds / 60)}m).`
          : "Switched to Always-On mode."
      );
    } catch (err) {
      setScaleToZeroInput(deployment.scale_to_zero);
      setIdleTimeoutInput(deployment.idle_timeout_seconds);
      setError(err instanceof Error ? err.message : "Could not update hosting mode.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleAddDomain = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newDomainInput.trim()) return;
    setBusyAction("add-domain");
    setError(null);
    try {
      const created = await addCustomDomain(projectId, newDomainInput.trim());
      setDomains((prev) => [...prev, created]);
      setNewDomainInput("");
      setNotice(`Added ${created.domain}. Configure DNS records below and click Verify DNS.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to add domain.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleVerifyDomain = async (domainId: string) => {
    setVerifyingId(domainId);
    setError(null);
    try {
      const res = await verifyCustomDomain(projectId, domainId);
      setDomains((prev) => prev.map((d) => (d.id === domainId ? res.domain : d)));
      if (res.verified) {
        setNotice(res.message);
      } else {
        setError(res.message);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "DNS verification failed.");
    } finally {
      setVerifyingId(null);
    }
  };

  const handleDeleteDomain = async (domainId: string) => {
    setBusyAction(`del-dom-${domainId}`);
    setError(null);
    try {
      await deleteCustomDomain(projectId, domainId);
      setDomains((prev) => prev.filter((d) => d.id !== domainId));
      setNotice("Custom domain removed.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to remove custom domain.");
    } finally {
      setBusyAction(null);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-[#0F172A]/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-label={`Deployments for ${projectName}`}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[88vh] w-full max-w-3xl flex-col overflow-hidden rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] shadow-sm">
        {/* Modal Header */}
        <div className="flex items-center justify-between border-b border-[#E5E7EB] bg-[#FFFFFF] px-5 py-3.5">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-[#A5F3FC] bg-[#ECFEFF] text-[#0891B2]">
              <Rocket className="h-4 w-4" />
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h2 className="truncate text-sm font-semibold text-[#111827]">
                  Production Deployments · {projectName}
                </h2>
                {deployment && <DeployStatusPill status={deployment.status} />}
                {deployment?.service_type === "static" && (
                  <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                    Static Site
                  </span>
                )}
                {deployment?.service_type === "worker" && (
                  <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[10px] font-medium text-[#111827]">
                    Background Worker
                  </span>
                )}
              </div>
              <p className="truncate font-mono text-[11px] text-[#64748B]">
                {deployment?.service_type === "worker"
                  ? "Always-On Worker (no public HTTP route)"
                  : deployment?.url ||
                    (deployBaseDomain ? `*.${deployBaseDomain}` : "Production hosting")}
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={onClose}
            aria-label="Close deployments dialog"
            className="inline-flex h-7 w-7 items-center justify-center rounded-md text-[#64748B] hover:bg-[#F8FAFC] hover:text-[#111827]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Summary / Action Strip */}
        <div className="border-b border-[#E5E7EB] bg-[#F8FAFC] px-5 py-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex items-center overflow-hidden rounded-md border border-[#E5E7EB] bg-[#FFFFFF]">
                <input
                  type="text"
                  value={subdomainInput}
                  onChange={(e) => setSubdomainInput(e.target.value)}
                  placeholder="my-app"
                  aria-label="Deployment subdomain"
                  className="h-8 w-36 bg-transparent px-2.5 font-mono text-xs text-[#111827] placeholder:text-[#94A3B8] focus:outline-none"
                />
                {deployBaseDomain && (
                  <span className="border-l border-[#E5E7EB] bg-[#F8FAFC] px-2 py-1.5 font-mono text-[11px] text-[#64748B]">
                    .{deployBaseDomain}
                  </span>
                )}
              </div>

              <input
                type="text"
                value={branchInput}
                onChange={(e) => setBranchInput(e.target.value)}
                placeholder={defaultBranch}
                aria-label="Deployment branch"
                className="h-8 w-28 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 font-mono text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
              />

              <button
                type="button"
                disabled={isDeploying || busyAction !== null}
                onClick={() => void handleDeploy()}
                className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#0891B2] px-3 text-xs font-medium text-white hover:bg-[#0E7490] disabled:opacity-50"
              >
                {isDeploying ? (
                  <>
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    <span>Deploying...</span>
                  </>
                ) : (
                  <>
                    <Rocket className="h-3.5 w-3.5" />
                    <span>{deployment ? "Redeploy" : "Deploy Live"}</span>
                  </>
                )}
              </button>

              {deployment && (
                <>
                  {deployment.status === "live" || deployment.status === "sleeping" ? (
                    <button
                      type="button"
                      disabled={busyAction !== null || isDeploying}
                      onClick={() => void handleStop()}
                      className="inline-flex h-8 items-center gap-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-xs font-medium text-[#111827] hover:border-[#FCA5A5] hover:text-[#DC2626] disabled:opacity-50"
                    >
                      <CircleStop className="h-3.5 w-3.5 text-[#DC2626]" />
                      <span>{busyAction === "stop" ? "Stopping..." : "Stop"}</span>
                    </button>
                  ) : null}

                  <button
                    type="button"
                    disabled={busyAction !== null || isDeploying || !deployment.active_release_id}
                    onClick={() => void handleRestart()}
                    className="inline-flex h-8 items-center gap-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F1F5F9] disabled:opacity-50"
                  >
                    {deployment.status === "stopped" ? (
                      <Play className="h-3.5 w-3.5 text-[#0891B2]" />
                    ) : (
                      <RefreshCw className="h-3.5 w-3.5 text-[#64748B]" />
                    )}
                    <span>{busyAction === "restart" ? "Restarting..." : "Restart"}</span>
                  </button>
                </>
              )}
            </div>

            {deployment?.url && (
              <div className="flex items-center gap-1.5">
                <a
                  href={deployment.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex h-8 items-center gap-1 rounded-md border border-[#A5F3FC] bg-[#ECFEFF] px-2.5 font-mono text-xs font-medium text-[#0E7490] hover:bg-[#CFFAFE]"
                >
                  <span>Visit Live</span>
                  <ExternalLink className="h-3 w-3" />
                </a>
                <button
                  type="button"
                  onClick={() => void copyText("live-url", deployment.url)}
                  aria-label="Copy live deployment URL"
                  className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] hover:text-[#111827]"
                >
                  {copiedKey === "live-url" ? (
                    <Check className="h-3.5 w-3.5 text-[#16A34A]" />
                  ) : (
                    <Copy className="h-3.5 w-3.5" />
                  )}
                </button>
              </div>
            )}
          </div>

          {/* Hosting Mode Row (Scale-to-Zero vs Always-On) */}
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-[#E5E7EB] pt-2.5 text-xs">
            <div className="flex flex-wrap items-center gap-3">
              <span className="font-medium text-[#64748B]">Hosting Mode:</span>
              {deployment?.service_type === "static" ? (
                <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 text-[11px] font-medium text-[#0E7490]">
                  Shared Static Host (0 idle RAM)
                </span>
              ) : deployment?.service_type === "worker" ? (
                <span className="rounded border border-[#E5E7EB] bg-[#FFFFFF] px-2 py-0.5 text-[11px] font-medium text-[#111827]">
                  Always-On Worker
                </span>
              ) : (
                <>
                  <div className="inline-flex rounded-md border border-[#E5E7EB] bg-[#FFFFFF] p-0.5">
                    <button
                      type="button"
                      disabled={busyAction === "settings"}
                      onClick={() => void handleUpdateScaleSettings(true, idleTimeoutInput)}
                      className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                        scaleToZeroInput
                          ? "bg-[#ECFEFF] text-[#0E7490]"
                          : "text-[#64748B] hover:text-[#111827]"
                      }`}
                    >
                      Scale-to-Zero
                    </button>
                    <button
                      type="button"
                      disabled={busyAction === "settings"}
                      onClick={() => void handleUpdateScaleSettings(false, idleTimeoutInput)}
                      className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                        !scaleToZeroInput
                          ? "bg-[#111827] text-white"
                          : "text-[#64748B] hover:text-[#111827]"
                      }`}
                    >
                      Always-On
                    </button>
                  </div>
                  {scaleToZeroInput && (
                    <label className="inline-flex items-center gap-1.5 text-[11px] text-[#64748B]">
                      <span>Idle sleep:</span>
                      <select
                        aria-label="Scale-to-zero idle timeout"
                        value={idleTimeoutInput}
                        disabled={busyAction === "settings"}
                        onChange={(e) =>
                          void handleUpdateScaleSettings(true, Number(e.target.value))
                        }
                        className="h-6 rounded border border-[#E5E7EB] bg-[#FFFFFF] px-1.5 font-mono text-[11px] text-[#111827]"
                      >
                        <option value={300}>5m</option>
                        <option value={900}>15m</option>
                        <option value={1800}>30m</option>
                        <option value={3600}>1h</option>
                      </select>
                    </label>
                  )}
                </>
              )}
              {deployment?.managed_pg_enabled && (
                <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                  Managed Postgres
                </span>
              )}
              {deployment?.managed_redis_enabled && (
                <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                  Managed Redis
                </span>
              )}
              {deployment?.services && deployment.services.length > 1 && (
                <span className="rounded border border-[#E5E7EB] bg-white px-2 py-0.5 font-mono text-[10px] text-[#64748B]">
                  {deployment.services.length} services
                </span>
              )}
            </div>

            {deployment && (
              <div>
                {confirmDelete ? (
                  <div className="inline-flex items-center gap-1.5">
                    <button
                      type="button"
                      disabled={busyAction !== null}
                      onClick={() => void handleDelete()}
                      className="rounded border border-[#DC2626] bg-[#DC2626] px-2 py-0.5 text-[11px] font-medium text-white hover:bg-[#B91C1C]"
                    >
                      {busyAction === "delete" ? "Deleting..." : "Confirm Delete"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmDelete(false)}
                      className="rounded border border-[#E5E7EB] bg-white px-2 py-0.5 text-[11px] text-[#64748B]"
                    >
                      Cancel
                    </button>
                  </div>
                ) : (
                  <button
                    type="button"
                    onClick={() => setConfirmDelete(true)}
                    className="inline-flex items-center gap-1 text-[11px] text-[#64748B] hover:text-[#DC2626]"
                  >
                    <Trash2 className="h-3 w-3" />
                    <span>Delete Deployment</span>
                  </button>
                )}
              </div>
            )}
          </div>
        </div>

        {/* New Commit Available Banner (Manual mode) */}
        {(projectState?.latest_remote_sha || projectState?.latest_commit_sha) &&
          (projectState.latest_remote_sha || projectState.latest_commit_sha) !==
            deployment?.releases?.[0]?.commit_sha && (
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#A5F3FC] bg-[#ECFEFF] px-5 py-2 text-xs text-[#0E7490]">
              <div className="flex flex-wrap items-center gap-2 min-w-0">
                <span className="font-semibold">New commit available on GitHub</span>
                <span className="rounded border border-[#A5F3FC] bg-white px-1.5 py-0.5 font-mono text-[11px]">
                  @{(projectState.latest_remote_sha || projectState.latest_commit_sha || "").slice(0, 7)}
                </span>
                {(projectState.latest_remote_commit_msg || projectState.latest_commit_message) && (
                  <span className="truncate max-w-md text-[#111827]">
                    {projectState.latest_remote_commit_msg || projectState.latest_commit_message}
                  </span>
                )}
              </div>
              <button
                type="button"
                disabled={isDeploying || busyAction !== null}
                onClick={() => void handleDeploy(false)}
                className="inline-flex h-7 items-center gap-1 rounded-md bg-[#0891B2] px-2.5 text-[11px] font-medium text-white hover:bg-[#0E7490] disabled:opacity-50"
              >
                <Rocket className="h-3 w-3" />
                <span>Deploy Now</span>
              </button>
            </div>
          )}

        {/* Alerts */}
        {(error || notice) && (
          <div className="border-b border-[#E5E7EB] px-5 py-2">
            {error && (
              <div className="flex items-start gap-2 rounded-md border border-[#FECACA] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{error}</span>
              </div>
            )}
            {notice && !error && (
              <div className="flex items-start gap-2 rounded-md border border-[#A5F3FC] bg-[#ECFEFF] px-3 py-2 text-xs text-[#0E7490]">
                <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{notice}</span>
              </div>
            )}
          </div>
        )}

        {/* Navigation Tabs */}
        <div className="flex items-center gap-1 border-b border-[#E5E7EB] bg-[#FFFFFF] px-5 pt-2">
          <button
            type="button"
            onClick={() => setActiveTab("releases")}
            className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium ${
              activeTab === "releases"
                ? "border-[#0891B2] text-[#0E7490]"
                : "border-transparent text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <History className="h-3.5 w-3.5" />
            <span>Releases</span>
            {deployment && (
              <span className="rounded bg-[#F8FAFC] px-1.5 font-mono text-[10px] text-[#64748B]">
                {deployment.releases.length}
              </span>
            )}
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("settings")}
            className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium ${
              activeTab === "settings"
                ? "border-[#0891B2] text-[#0E7490]"
                : "border-transparent text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <span>Settings</span>
            <span className="rounded bg-[#F8FAFC] px-1.5 font-mono text-[10px] text-[#64748B]">
              {runtimeInput}
            </span>
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("domains")}
            className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium ${
              activeTab === "domains"
                ? "border-[#0891B2] text-[#0E7490]"
                : "border-transparent text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <Globe className="h-3.5 w-3.5" />
            <span>Custom Domains</span>
            {domains.length > 0 && (
              <span className="rounded bg-[#F8FAFC] px-1.5 font-mono text-[10px] text-[#64748B]">
                {domains.length}
              </span>
            )}
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("observability")}
            className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium ${
              activeTab === "observability"
                ? "border-[#0891B2] text-[#0E7490]"
                : "border-transparent text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <Activity className="h-3.5 w-3.5" />
            <span>Metrics & Logs</span>
          </button>
        </div>

        {/* Body Content */}
        <div className="flex-1 overflow-y-auto p-5">
          {isLoading ? (
            <div className="flex items-center justify-center py-12 text-xs text-[#64748B]">
              <Loader2 className="mr-2 h-4 w-4 animate-spin text-[#0891B2]" />
              Loading deployment state...
            </div>
          ) : activeTab === "releases" ? (
            !deployment ? (
              <div className="rounded-md border border-dashed border-[#E5E7EB] bg-[#F8FAFC] p-6 text-center">
                <p className="text-sm font-medium text-[#111827]">
                  No production deployment yet
                </p>
                <p className="mt-1 text-xs text-[#64748B]">
                  Pick a subdomain above and click <strong>Deploy Live</strong> to build a hardened
                  production container with automatic HTTPS routing.
                </p>
              </div>
            ) : (
              <div className="space-y-3">
                {deployment.last_error && (
                  <div className="rounded-md border border-[#FECACA] bg-[#FEF2F2] p-3 text-xs text-[#DC2626]">
                    <strong>Last Error:</strong> {deployment.last_error}
                  </div>
                )}
                <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
                  <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                    <div className="text-[10px] uppercase tracking-wide text-[#64748B]">Memory</div>
                    <div className="mt-0.5 font-mono text-xs font-semibold text-[#111827]">
                      {deployment.memory_limit_mb} MB
                    </div>
                  </div>
                  <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                    <div className="text-[10px] uppercase tracking-wide text-[#64748B]">CPU</div>
                    <div className="mt-0.5 font-mono text-xs font-semibold text-[#111827]">
                      {deployment.cpu_limit} vCPU
                    </div>
                  </div>
                  <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                    <div className="text-[10px] uppercase tracking-wide text-[#64748B]">Port</div>
                    <div className="mt-0.5 font-mono text-xs font-semibold text-[#111827]">
                      :{deployment.detected_port ?? 3000}
                    </div>
                  </div>
                  <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                    <div className="text-[10px] uppercase tracking-wide text-[#64748B]">Volume</div>
                    <div className="mt-0.5 truncate font-mono text-xs font-semibold text-[#111827]">
                      {deployment.data_volume_name || "ephemeral"}
                    </div>
                  </div>
                </div>

                <div className="divide-y divide-[#E5E7EB] rounded-md border border-[#E5E7EB]">
                  {deployment.releases.map((rel, relIdx) => {
                    const isActive = rel.id === deployment.active_release_id;
                    const canRollback =
                      !isActive &&
                      (rel.status === "superseded" || rel.status === "stopped" || rel.status === "live");
                    const logTail = rel.diagnostic?.log_tail ?? [];
                    const hasLogs = logTail.length > 0;
                    const defaultOpen = rel.status === "failed" && relIdx === 0 && hasLogs;
                    const isLogsOpen = expandedLogIds[rel.id] ?? defaultOpen;
                    return (
                      <div
                        key={rel.id}
                        className="space-y-2 px-3.5 py-2.5 text-xs"
                      >
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex items-center gap-2">
                              <span className="font-mono font-semibold text-[#111827]">
                                v{rel.version}
                              </span>
                              {isActive ? (
                                <span className="rounded border border-[#BBF7D0] bg-[#F0FDF4] px-1.5 py-0.5 text-[10px] font-medium text-[#15803D]">
                                  Active
                                </span>
                              ) : (
                                <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[10px] text-[#64748B]">
                                  {rel.status}
                                </span>
                              )}
                              {rel.commit_sha && (
                                <span className="font-mono text-[11px] text-[#64748B]">
                                  @{rel.commit_sha.slice(0, 7)}
                                </span>
                              )}
                              {typeof rel.build_duration_ms === "number" && (
                                <span className="font-mono text-[11px] text-[#64748B]">
                                  {(rel.build_duration_ms / 1000).toFixed(1)}s
                                </span>
                              )}
                            </div>
                            {rel.error && (
                              <p className="whitespace-pre-wrap break-words text-[11px] leading-relaxed text-[#DC2626]">
                                {rel.error}
                              </p>
                            )}
                            {rel.diagnostic?.suggested_action && rel.status === "failed" && (
                              <p className="text-[11px] text-[#64748B]">
                                {rel.diagnostic.suggested_action}
                              </p>
                            )}
                            {hasLogs && (
                              <div className="pt-1">
                                <button
                                  type="button"
                                  onClick={() =>
                                    setExpandedLogIds((prev) => ({
                                      ...prev,
                                      [rel.id]: !isLogsOpen,
                                    }))
                                  }
                                  className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-2 py-0.5 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0E7490]"
                                >
                                  {isLogsOpen ? (
                                    <ChevronDown className="h-3 w-3" />
                                  ) : (
                                    <ChevronRight className="h-3 w-3" />
                                  )}
                                  <span>
                                    {isLogsOpen
                                      ? "Hide build log excerpt"
                                      : `View build log excerpt (${logTail.length} lines)`}
                                  </span>
                                </button>
                              </div>
                            )}
                          </div>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <Link
                              href={`/projects/${encodeURIComponent(projectId)}/deployments/${encodeURIComponent(rel.id)}`}
                              className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#64748B] hover:border-[#0891B2] hover:text-[#111827]"
                            >
                              <span>Inspect</span>
                            </Link>
                            {canRollback && (
                              <button
                                type="button"
                                disabled={busyAction !== null || isDeploying}
                                onClick={() => void handleRollback(rel.id, rel.version)}
                                className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0E7490] disabled:opacity-50"
                              >
                                <RotateCcw className="h-3 w-3" />
                                <span>
                                  {busyAction === `rollback-${rel.id}` ? "Rolling back..." : "Rollback"}
                                </span>
                              </button>
                            )}
                          </div>
                        </div>
                        {hasLogs && isLogsOpen && (
                          <div className="overflow-hidden rounded-md border border-[#FECACA] bg-[#FEF2F2]/60">
                            <div className="flex items-center justify-between border-b border-[#FECACA] bg-[#FEF2F2] px-2.5 py-1 text-[10px] font-medium text-[#B91C1C]">
                              <span>Compiler & Build Log Tail ({logTail.length} lines)</span>
                              <button
                                type="button"
                                onClick={() => void copyText(`rel-log-${rel.id}`, logTail.join("\n"))}
                                className="inline-flex items-center gap-1 rounded border border-[#FECACA] bg-white px-1.5 py-0.5 text-[10px] text-[#B91C1C] hover:bg-[#FEF2F2]"
                              >
                                {copiedKey === `rel-log-${rel.id}` ? (
                                  <>
                                    <Check className="h-2.5 w-2.5" />
                                    <span>Copied</span>
                                  </>
                                ) : (
                                  <>
                                    <Copy className="h-2.5 w-2.5" />
                                    <span>Copy</span>
                                  </>
                                )}
                              </button>
                            </div>
                            <pre className="max-h-56 overflow-auto p-2.5 font-mono text-[11px] leading-5 text-[#111827]">
                              {logTail.join("\n")}
                            </pre>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )
          ) : activeTab === "domains" ? (
            <div className="space-y-4">
              <form onSubmit={(e) => void handleAddDomain(e)} className="flex gap-2">
                <input
                  type="text"
                  value={newDomainInput}
                  onChange={(e) => setNewDomainInput(e.target.value)}
                  placeholder="app.yourdomain.com"
                  aria-label="Custom domain hostname"
                  className="h-8 flex-1 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-3 font-mono text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
                />
                <button
                  type="submit"
                  disabled={!newDomainInput.trim() || busyAction === "add-domain"}
                  className="inline-flex h-8 items-center gap-1 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937] disabled:opacity-50"
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>{busyAction === "add-domain" ? "Adding..." : "Add Domain"}</span>
                </button>
              </form>

              {domains.length === 0 ? (
                <div className="rounded-md border border-dashed border-[#E5E7EB] bg-[#F8FAFC] p-5 text-center text-xs text-[#64748B]">
                  No custom domains added yet. Attach your own domain with automatic Let&apos;s Encrypt TLS.
                </div>
              ) : (
                <div className="space-y-2.5">
                  {domains.map((dom) => (
                    <div
                      key={dom.id}
                      className="rounded-md border border-[#E5E7EB] bg-[#FFFFFF] p-3.5 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="font-mono font-semibold text-[#111827]">
                            {dom.domain}
                          </span>
                          {dom.verified ? (
                            <span className="inline-flex items-center gap-1 rounded-full border border-[#BBF7D0] bg-[#F0FDF4] px-2 py-0.5 text-[10px] font-medium text-[#15803D]">
                              <CheckCircle2 className="h-3 w-3" />
                              Verified & TLS Active
                            </span>
                          ) : (
                            <span className="inline-flex items-center gap-1 rounded-full border border-[#FDE68A] bg-[#FFFBEB] px-2 py-0.5 text-[10px] font-medium text-[#B45309]">
                              Pending DNS
                            </span>
                          )}
                        </div>
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={verifyingId === dom.id}
                            onClick={() => void handleVerifyDomain(dom.id)}
                            className="inline-flex h-7 items-center gap-1 rounded-md border border-[#A5F3FC] bg-[#ECFEFF] px-2.5 text-[11px] font-medium text-[#0E7490] hover:bg-[#CFFAFE] disabled:opacity-50"
                          >
                            {verifyingId === dom.id ? "Verifying..." : "Verify DNS"}
                          </button>
                          <button
                            type="button"
                            aria-label={`Delete ${dom.domain}`}
                            disabled={busyAction === `del-dom-${dom.id}`}
                            onClick={() => void handleDeleteDomain(dom.id)}
                            className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-[#E5E7EB] text-[#64748B] hover:border-[#FCA5A5] hover:text-[#DC2626]"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>

                      {!dom.verified && (
                        <div className="mt-2.5 space-y-1.5 rounded border border-[#E5E7EB] bg-[#F8FAFC] p-2.5 text-[11px] text-[#475569]">
                          <div>Add either DNS record, then click <strong>Verify DNS</strong>:</div>
                          <div className="flex flex-wrap items-center justify-between gap-2 font-mono">
                            <span>
                              CNAME <strong>{dom.domain}</strong> → <strong>{dom.cname_target}</strong>
                            </span>
                            <button
                              type="button"
                              onClick={() => void copyText(`cname-${dom.id}`, dom.cname_target)}
                              className="text-[10px] text-[#0891B2] hover:underline"
                            >
                              {copiedKey === `cname-${dom.id}` ? "Copied" : "Copy Target"}
                            </button>
                          </div>
                          <div className="flex flex-wrap items-center justify-between gap-2 font-mono">
                            <span className="truncate">
                              TXT <strong>{dom.txt_record_name}</strong> ={" "}
                              <strong>{dom.txt_record_value}</strong>
                            </span>
                            <button
                              type="button"
                              onClick={() => void copyText(`txt-${dom.id}`, dom.txt_record_value)}
                              className="text-[10px] text-[#0891B2] hover:underline"
                            >
                              {copiedKey === `txt-${dom.id}` ? "Copied" : "Copy Token"}
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          ) : activeTab === "observability" ? (
            !deployment ? (
            <div className="rounded-md border border-dashed border-[#E5E7EB] bg-[#F8FAFC] p-6 text-center text-xs text-[#64748B]">
              Deploy the project first to view live metrics and container logs.
            </div>
          ) : (
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-[#111827]">
                  Live Container Metrics (auto-refresh 5s)
                </span>
                <button
                  type="button"
                  onClick={() => void loadObservability()}
                  className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-[11px] font-medium text-[#64748B] hover:text-[#111827]"
                >
                  <RefreshCw className="h-3 w-3" />
                  <span>Refresh</span>
                </button>
              </div>

              {metrics && (
                <>
                  {metrics.crash_reason && (
                    <div className="rounded-md border border-[#FECACA] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
                      <strong>Crash Detected:</strong> {metrics.crash_reason}
                    </div>
                  )}
                  <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
                    <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                      <div className="text-[10px] uppercase tracking-wide text-[#64748B]">CPU</div>
                      <div className="mt-0.5 font-mono text-sm font-semibold text-[#111827]">
                        {metrics.cpu_percent.toFixed(1)}%
                      </div>
                    </div>
                    <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                      <div className="text-[10px] uppercase tracking-wide text-[#64748B]">Memory</div>
                      <div className="mt-0.5 font-mono text-sm font-semibold text-[#111827]">
                        {formatBytes(metrics.memory_usage_bytes)}{" "}
                        <span className="text-[11px] font-normal text-[#64748B]">
                          ({metrics.memory_percent.toFixed(0)}%)
                        </span>
                      </div>
                    </div>
                    <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                      <div className="text-[10px] uppercase tracking-wide text-[#64748B]">Uptime</div>
                      <div className="mt-0.5 font-mono text-sm font-semibold text-[#111827]">
                        {formatUptime(metrics.uptime_seconds)}
                      </div>
                    </div>
                    <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5">
                      <div className="text-[10px] uppercase tracking-wide text-[#64748B]">Restarts</div>
                      <div className="mt-0.5 font-mono text-sm font-semibold text-[#111827]">
                        {metrics.restart_count}
                      </div>
                    </div>
                  </div>
                </>
              )}

              <div className="overflow-hidden rounded-md border border-[#E5E7EB] bg-[#F8FAFC]">
                <div className="flex items-center justify-between border-b border-[#E5E7EB] bg-[#FFFFFF] px-3 py-1.5">
                  <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[#64748B]">
                    <ScrollText className="h-3.5 w-3.5" />
                    Runtime Logs
                  </span>
                  <button
                    type="button"
                    onClick={() => void copyText("deploy-logs", (logs?.lines ?? []).join("\n"))}
                    className="inline-flex items-center gap-1 text-[11px] text-[#64748B] hover:text-[#111827]"
                  >
                    {copiedKey === "deploy-logs" ? (
                      <>
                        <Check className="h-3 w-3 text-[#16A34A]" />
                        <span>Copied</span>
                      </>
                    ) : (
                      <>
                        <Copy className="h-3 w-3" />
                        <span>Copy Logs</span>
                      </>
                    )}
                  </button>
                </div>
                <pre className="max-h-56 overflow-auto p-3 font-mono text-[11px] leading-5 text-[#111827]">
                  {logs && logs.lines.length > 0
                    ? logs.lines.join("\n")
                    : "No deployment runtime logs available yet."}
                </pre>
              </div>
            </div>
          )) : (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-3">
                <div>
                  <div className="text-xs font-semibold text-[#111827]">
                    Deterministic Manual Deploy Config
                  </div>
                  <div className="text-[11px] text-[#64748B]">
                    Executes your exact runtime, commands, source mode, and hosting policy—never auto-detected.
                  </div>
                </div>
                <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[10px] font-medium text-[#0E7490]">
                  Manual Only
                </span>
              </div>

              <ManualDeployConfigForm
                value={manualDraft}
                onChange={handleManualDraftChange}
                showBranch={false}
                showSourceMode={true}
                showEnvVars={true}
                compact={true}
                validationError={manualValidationError}
              />

              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[#E5E7EB] pt-3">
                <div className="flex flex-wrap items-center gap-2 text-xs text-[#64748B]">
                  <span>Hosting:</span>
                  <span className="font-mono text-[#111827]">
                    {scaleToZeroInput ? `Scale-to-Zero (${Math.round(idleTimeoutInput / 60)}m)` : "Always-On"}
                  </span>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={busyAction !== null || isDeploying}
                    onClick={() => void handleSaveProjectSettings()}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-50"
                  >
                    {busyAction === "save-settings" ? "Saving..." : "Save Config"}
                  </button>
                  <button
                    type="button"
                    disabled={isDeploying || busyAction !== null || Boolean(manualValidationError)}
                    onClick={() => void handleDeploy(true)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#0891B2] px-3 text-xs font-medium text-white hover:bg-[#0E7490] disabled:opacity-50"
                  >
                    <Rocket className="h-3.5 w-3.5" />
                    <span>Deploy Live</span>
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
