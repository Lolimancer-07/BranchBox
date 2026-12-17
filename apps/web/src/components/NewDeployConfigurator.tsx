"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  ClipboardPaste,
  Cpu,
  Database,
  Eye,
  EyeOff,
  FolderGit2,
  GitBranch,
  Globe,
  HardDrive,
  Layers,
  Loader2,
  Plus,
  RefreshCw,
  Rocket,
  Trash2,
} from "lucide-react";

import AccountMenu from "./AccountMenu";
import { BrandLogo } from "./BrandLogo";
import type {
  AuthConfigResponse,
  AuthUserResponse,
  GitHubInspectEnvVarHint,
  GitHubInspectResponse,
  ManualRuntime,
  ProjectServiceInput,
  ServiceType,
  SessionOverrides,
  SubdomainCheckResponse,
} from "./types";
import ManualDeployConfigForm from "./ManualDeployConfigForm";
import {
  createEmptyManualDraft,
  inferManualRuntimeFromInspect,
  manualDraftToConfig,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
} from "./ManualDeployPresets";
import {
  checkSubdomainAvailability,
  createGitProject,
  inspectGitHubRepo,
  triggerProjectDeploy,
} from "../lib/projects-client";

export interface EditableServiceRow {
  id: string;
  name: string;
  root_dir: string;
  service_type: ServiceType;
  route_prefix: string;
  framework_preset: string;
  install_cmd: string;
  build_cmd: string;
  start_cmd: string;
  output_dir: string;
  release_command: string;
  detected_port: number | null;
}

function buildEditableServices(
  res?: GitHubInspectResponse | null
): EditableServiceRow[] {
  if (!res?.services || res.services.length === 0) return [];
  return res.services.map((svc, idx) => ({
    id: `svc-${idx}-${svc.name}`,
    name: svc.name,
    root_dir: svc.root_dir || ".",
    service_type: svc.service_type || "web",
    route_prefix:
      svc.service_type === "worker" ? "" : svc.route_prefix || (idx === 0 ? "/" : `/${svc.name}`),
    framework_preset: svc.framework || "generic",
    install_cmd: svc.install_cmd || "",
    build_cmd: svc.build_cmd || "",
    start_cmd: svc.start_cmd || "",
    output_dir: svc.output_dir || "",
    release_command: svc.release_command || "",
    detected_port: svc.detected_port ?? null,
  }));
}

export interface EnvRow {
  id: string;
  key: string;
  value: string;
  isSecret: boolean;
  required?: boolean;
}

const FRAMEWORK_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "nextjs", label: "Next.js" },
  { value: "vite", label: "Vite (React / Vue / Vanilla)" },
  { value: "cra", label: "Create React App" },
  { value: "astro", label: "Astro" },
  { value: "sveltekit", label: "SvelteKit" },
  { value: "nuxt", label: "Nuxt" },
  { value: "node", label: "Node.js" },
  { value: "streamlit", label: "Streamlit (Python)" },
  { value: "fastapi", label: "FastAPI (Python)" },
  { value: "flask", label: "Flask (Python)" },
  { value: "django", label: "Django (Python)" },
  { value: "python", label: "Python" },
  { value: "static", label: "Static HTML" },
  { value: "dockerfile", label: "Dockerfile" },
  { value: "generic", label: "Custom / Generic" },
];

export function parseDotEnvBlock(raw: string): Array<{ key: string; value: string }> {
  const results: Map<string, string> = new Map();
  for (const rawLine of raw.split(/\r?\n/)) {
    let line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    if (line.startsWith("export ")) {
      line = line.slice("export ".length).trim();
    }
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) continue;
    const key = line.slice(0, eqIdx).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let val = line.slice(eqIdx + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    } else {
      const hashIdx = val.indexOf(" #");
      if (hashIdx !== -1) {
        val = val.slice(0, hashIdx).trim();
      }
    }
    results.set(key, val);
  }
  return Array.from(results.entries()).map(([key, value]) => ({ key, value }));
}

interface NewDeployConfiguratorProps {
  user: AuthUserResponse;
  authConfig?: AuthConfigResponse | null;
  onLogout: () => Promise<void> | void;
  initialRepo?: string;
  initialBranch?: string;
  initialInspect?: GitHubInspectResponse | null;
  onNavigate?: (path: string) => void;
}

export default function NewDeployConfigurator({
  user,
  authConfig,
  onLogout,
  initialRepo = "",
  initialBranch = "",
  initialInspect = null,
  onNavigate,
}: NewDeployConfiguratorProps) {
  const router = useRouter();
  const navigate = useCallback(
    (path: string) => {
      if (onNavigate) {
        onNavigate(path);
        return;
      }
      router.push(path);
    },
    [onNavigate, router]
  );

  const inspectSequence = useRef(0);
  const createdProject = useRef<string | null>(null);
  const [repoInput, setRepoInput] = useState(initialRepo);
  const [inspectData, setInspectData] = useState<GitHubInspectResponse | null>(
    initialInspect
  );
  const [isInspecting, setIsInspecting] = useState(
    Boolean(initialRepo && !initialInspect)
  );
  const [inspectError, setInspectError] = useState<string | null>(null);

  const [projectName, setProjectName] = useState(
    initialInspect?.name || initialRepo.split("/").pop() || ""
  );
  const [projectNameTouched, setProjectNameTouched] = useState(false);
  const [subdomain, setSubdomain] = useState(
    initialInspect?.suggested_subdomain || ""
  );
  const [subdomainTouched, setSubdomainTouched] = useState(false);
  const [subdomainCheck, setSubdomainCheck] =
    useState<SubdomainCheckResponse | null>(null);
  const [checkingSubdomain, setCheckingSubdomain] = useState(false);

  const [runtime, setRuntime] = useState<ManualRuntime>(() =>
    initialInspect ? inferManualRuntimeFromInspect(initialInspect) : "node20"
  );
  const [branch, setBranch] = useState(
    initialInspect?.branch || initialBranch || "main"
  );
  const [rootDir, setRootDir] = useState(initialInspect?.root_dir || ".");
  const [frameworkPreset, setFrameworkPreset] = useState(
    initialInspect?.framework || "generic"
  );
  const [installCmd, setInstallCmd] = useState(
    initialInspect?.install_cmd || ""
  );
  const [buildCmd, setBuildCmd] = useState(initialInspect?.build_cmd || "");
  const [startCmd, setStartCmd] = useState(initialInspect?.start_cmd || "");
  const [outputDir, setOutputDir] = useState(initialInspect?.output_dir || "");
  const [dockerfilePath, setDockerfilePath] = useState("Dockerfile");
  const [appPort, setAppPort] = useState<number>(
    initialInspect?.service_type === "static" ? 80 : 3000
  );
  const [healthcheckPath, setHealthcheckPath] = useState("/");
  const [releaseCommand, setReleaseCommand] = useState(
    initialInspect?.detected_release_command || ""
  );
  const [serviceType, setServiceType] = useState<ServiceType>(
    initialInspect?.service_type || "web"
  );
  const [attachManagedPg, setAttachManagedPg] = useState<boolean>(
    Boolean(initialInspect?.needs_postgres)
  );
  const [attachManagedRedis, setAttachManagedRedis] = useState<boolean>(
    Boolean(initialInspect?.needs_redis)
  );
  const [services, setServices] = useState<EditableServiceRow[]>(() =>
    buildEditableServices(initialInspect)
  );
  const [enableDataVolume, setEnableDataVolume] = useState<boolean>(
    Boolean(initialInspect?.uses_sqlite)
  );
  const [stripAmd64Platform, setStripAmd64Platform] = useState(false);

  const [envSectionOpen, setEnvSectionOpen] = useState(
    Boolean(
      initialInspect &&
        (initialInspect.env_example_keys.length > 0 ||
          (initialInspect.missing_env_vars?.length || 0) > 0)
    )
  );
  const [envRows, setEnvRows] = useState<EnvRow[]>(() => {
    const merged = new Map<string, GitHubInspectEnvVarHint>();
    for (const hint of initialInspect?.env_example_keys || []) {
      merged.set(hint.key, hint);
    }
    for (const hint of initialInspect?.missing_env_vars || []) {
      if (!merged.has(hint.key)) merged.set(hint.key, hint);
    }
    return Array.from(merged.values()).map((hint, idx) => ({
      id: `hint-${idx}-${hint.key}`,
      key: hint.key,
      value: "",
      isSecret: hint.is_secret,
      required: hint.required,
    }));
  });
  const [showPasteModal, setShowPasteModal] = useState(false);
  const [pasteText, setPasteText] = useState("");
  const [pasteFeedback, setPasteFeedback] = useState<string | null>(null);
  const [revealedIds, setRevealedIds] = useState<Record<string, boolean>>({});

  const [scaleToZero, setScaleToZero] = useState(true);
  const [isDeploying, setIsDeploying] = useState(false);
  const [isSavingOnly, setIsSavingOnly] = useState(false);
  const [deployError, setDeployError] = useState<string | null>(null);

  const manualDraft: ManualDeployConfigDraft = useMemo(
    () =>
      createEmptyManualDraft({
        runtime,
        branch: branch || inspectData?.default_branch || "main",
        source_mode: "git",
        hosting_mode: scaleToZero ? "scale_to_zero" : "always_on",
        idle_sleep_minutes: 15,
        root_directory: rootDir || ".",
        install_command: installCmd,
        build_command: buildCmd,
        start_command: startCmd,
        output_directory: outputDir || (runtime === "static" ? "dist" : ""),
        dockerfile_path: dockerfilePath || "Dockerfile",
        app_port: appPort || (runtime === "static" ? 80 : 3000),
        healthcheck_path: healthcheckPath || "/",
      }),
    [
      runtime,
      branch,
      inspectData?.default_branch,
      scaleToZero,
      rootDir,
      installCmd,
      buildCmd,
      startCmd,
      outputDir,
      dockerfilePath,
      appPort,
      healthcheckPath,
    ]
  );

  const handleManualDraftChange = useCallback(
    (next: ManualDeployConfigDraft) => {
      setRuntime(next.runtime);
      if (next.root_directory !== undefined) setRootDir(next.root_directory);
      setInstallCmd(next.install_command);
      setBuildCmd(next.build_command);
      setStartCmd(next.start_command);
      setOutputDir(next.output_directory);
      setDockerfilePath(next.dockerfile_path || "Dockerfile");
      const parsedPort = Number(next.app_port);
      if (Number.isInteger(parsedPort) && parsedPort >= 1 && parsedPort <= 65535) {
        setAppPort(parsedPort);
      }
      setHealthcheckPath(next.healthcheck_path || "/");
      if (next.runtime === "static") {
        setServiceType("static");
      } else if (serviceType === "static") {
        setServiceType("web");
      }
    },
    [serviceType]
  );

  const manualValidationError = useMemo(() => {
    if (services.length >= 2) return null;
    return validateManualDeployDraft(manualDraft);
  }, [manualDraft, services.length]);

  const applyInspectionResult = useCallback(
    (res: GitHubInspectResponse, preserveTouchedNames: boolean) => {
      setInspectData(res);
      setBranch(res.branch);
      setRootDir(res.root_dir);
      setFrameworkPreset(res.framework);
      setServiceType(res.service_type || "web");
      setRuntime(inferManualRuntimeFromInspect(res));
      setAppPort(res.service_type === "static" ? 80 : 3000);
      setEnableDataVolume(Boolean(res.uses_sqlite));
      setStripAmd64Platform(false);
      setInstallCmd(res.install_cmd);
      setBuildCmd(res.build_cmd);
      setStartCmd(res.start_cmd);
      setOutputDir(res.output_dir);
      setReleaseCommand(res.detected_release_command || "");
      setAttachManagedPg(Boolean(res.needs_postgres));
      setAttachManagedRedis(Boolean(res.needs_redis));
      setServices(buildEditableServices(res));

      if (!preserveTouchedNames || !projectNameTouched) {
        setProjectName(
          res.root_dir !== "."
            ? `${res.name}-${res.root_dir.split("/").pop()}`
            : res.name
        );
      }
      if (!preserveTouchedNames || !subdomainTouched) {
        setSubdomain(res.suggested_subdomain);
      }
      const combinedHints = [
        ...res.env_example_keys,
        ...(res.missing_env_vars || []),
      ];
      if (combinedHints.length > 0) {
        setEnvSectionOpen(true);
        setEnvRows((prev) => {
          const existingByKey = new Map(
            prev.filter((r) => r.key.trim()).map((r) => [r.key.trim(), r])
          );
          for (const hint of combinedHints) {
            if (!existingByKey.has(hint.key)) {
              existingByKey.set(hint.key, {
                id: `hint-${hint.key}`,
                key: hint.key,
                value: "",
                isSecret: hint.is_secret,
                required: hint.required,
              });
            }
          }
          return Array.from(existingByKey.values());
        });
      }
    },
    [projectNameTouched, subdomainTouched]
  );

  const runInspect = useCallback(
    async (targetRepo: string, nextBranch?: string, nextRootDir?: string) => {
      const cleaned = targetRepo.trim();
      if (!cleaned) return;
      const sequence = ++inspectSequence.current;
      setIsInspecting(true);
      setInspectError(null);
      try {
        const res = await inspectGitHubRepo({
          full_name: cleaned,
          branch: nextBranch,
          root_dir: nextRootDir,
        });
        if (sequence !== inspectSequence.current) return;
        applyInspectionResult(res, Boolean(inspectData));
      } catch (err) {
        if (sequence !== inspectSequence.current) return;
        setInspectError(
          err instanceof Error
            ? err.message
            : "Failed to inspect GitHub repository."
        );
      } finally {
        if (sequence === inspectSequence.current) setIsInspecting(false);
      }
    },
    [applyInspectionResult, inspectData]
  );

  useEffect(() => {
    if (!initialRepo || initialInspect) return;
    let active = true;
    void inspectGitHubRepo({
      full_name: initialRepo.trim(),
      branch: initialBranch || undefined,
    })
      .then((res) => {
        if (!active) return;
        applyInspectionResult(res, false);
        setInspectError(null);
      })
      .catch((err) => {
        if (!active) return;
        setInspectError(
          err instanceof Error
            ? err.message
            : "Failed to inspect GitHub repository."
        );
      })
      .finally(() => {
        if (active) setIsInspecting(false);
      });
    return () => {
      active = false;
    };
    // Run only once on mount for initial query param
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Debounced live subdomain availability check
  useEffect(() => {
    const clean = subdomain.trim().toLowerCase();
    if (!clean || clean.length < 2) {
      return;
    }
    let active = true;
    const timer = setTimeout(() => {
      setCheckingSubdomain(true);
      void checkSubdomainAvailability(clean)
        .then((res) => {
          if (active) setSubdomainCheck(res);
        })
        .catch(() => {
          if (active) setSubdomainCheck(null);
        })
        .finally(() => {
          if (active) setCheckingSubdomain(false);
        });
    }, 280);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [subdomain]);

  function handleAddEnvRow() {
    setEnvSectionOpen(true);
    setEnvRows((prev) => [
      ...prev,
      {
        id: `row-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        key: "",
        value: "",
        isSecret: false,
      },
    ]);
  }

  function handleUpdateEnvRow(id: string, patch: Partial<EnvRow>) {
    setEnvRows((prev) =>
      prev.map((row) => (row.id === id ? { ...row, ...patch } : row))
    );
  }

  function handleRemoveEnvRow(id: string) {
    setEnvRows((prev) => prev.filter((row) => row.id !== id));
  }

  function handleApplyDotEnvPaste() {
    const parsed = parseDotEnvBlock(pasteText);
    if (parsed.length === 0) {
      setPasteFeedback("No valid KEY=VALUE pairs detected.");
      return;
    }
    setEnvRows((prev) => {
      const merged = new Map(
        prev.filter((r) => r.key.trim()).map((r) => [r.key.trim(), r])
      );
      for (const item of parsed) {
        const prevRow = merged.get(item.key);
        const secretGuess = /secret|key|token|password|dsn|url|auth|jwt/i.test(
          item.key
        );
        merged.set(item.key, {
          id: prevRow?.id ?? `paste-${item.key}-${Date.now()}`,
          key: item.key,
          value: item.value,
          isSecret: prevRow?.isSecret ?? secretGuess,
          required: prevRow?.required,
        });
      }
      return Array.from(merged.values());
    });
    setPasteText("");
    setShowPasteModal(false);
    setEnvSectionOpen(true);
    setPasteFeedback(`Imported ${parsed.length} variable${parsed.length === 1 ? "" : "s"}.`);
  }

  async function createConfiguredProject() {
    if (!inspectData) {
      throw new Error("Inspect a repository first.");
    }
    const secrets: Record<string, string> = {};
    for (const row of envRows) {
      const k = row.key.trim();
      if (!k || row.value === "") continue;
      secrets[k] = row.value;
    }

    const effectiveInstall = installCmd.trim();
    const effectiveBuild = buildCmd.trim();
    const effectiveStart = startCmd.trim();
    const effectiveOutput = outputDir.trim();
    const effectiveDockerfile = dockerfilePath.trim() || "Dockerfile";
    const effectivePort = Number.isFinite(Number(appPort)) && Number(appPort) >= 1 && Number(appPort) <= 65535
      ? Number(appPort)
      : 3000;
    const effectiveHc = healthcheckPath.trim() || "/";

    const manualConfig = manualDraftToConfig(manualDraft);

    const overrides: SessionOverrides = {
      deploy_mode: "manual",
      runtime,
      root_subdir: rootDir && rootDir !== "." ? rootDir : null,
      framework_preset: frameworkPreset || null,
      install_cmd: effectiveInstall || null,
      build_cmd: effectiveBuild || null,
      start_cmd: effectiveStart || null,
      output_dir: effectiveOutput || null,
      dockerfile_path: runtime === "dockerfile" ? effectiveDockerfile : null,
      port: effectivePort,
      healthcheck_path: effectiveHc,
      ...(stripAmd64Platform ? { strip_amd64_platform: true } : {}),
    };

    const serviceInputs: ProjectServiceInput[] =
      services.length >= 2
        ? services
            .filter((s) => s.name.trim())
            .map((s, idx) => ({
              name: s.name.trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-"),
              root_dir: s.root_dir.trim() || ".",
              service_type: s.service_type,
              route_prefix:
                s.service_type === "worker"
                  ? null
                  : s.route_prefix.trim() || (idx === 0 ? "/" : `/${s.name.trim()}`),
              framework_preset: s.framework_preset || undefined,
              install_cmd: s.install_cmd.trim() || undefined,
              build_cmd: s.build_cmd.trim() || undefined,
              start_cmd: s.start_cmd.trim() || undefined,
              output_dir: s.output_dir.trim() || undefined,
              release_command: s.release_command.trim() || undefined,
              detected_port: s.detected_port ?? undefined,
              sort_order: idx,
            }))
        : [];

    const project = createdProject.current
      ? { id: createdProject.current }
      : await createGitProject({
          repoUrl: inspectData.html_url,
          name: projectName.trim() || inspectData.name,
          branch: branch || inspectData.default_branch,
          overrides,
          secrets,
          autoStart: false,
          deployImmediately: false,
          deployMode: "manual",
          autoDeployOnPush: false,
          runtime,
          rootDirectory: rootDir || ".",
          installCommand: effectiveInstall || undefined,
          buildCommand: effectiveBuild || undefined,
          startCommand: effectiveStart || undefined,
          outputDirectory: effectiveOutput || undefined,
          dockerfilePath: effectiveDockerfile,
          appPort: effectivePort,
          healthcheckPath: effectiveHc,
          sourceMode: "git",
          hostingMode: scaleToZero ? "scale_to_zero" : "always_on",
          idleSleepMinutes: 15,
          manualConfig,
          attachManagedPg,
          attachManagedRedis,
          services: serviceInputs,
        });
    createdProject.current = project.id;
    return {
      project,
      overrides,
      serviceInputs,
      effectiveInstall,
      effectiveBuild,
      effectiveStart,
      effectiveOutput,
      effectiveDockerfile,
      effectivePort,
      effectiveHc,
    };
  }

  async function handleSaveWithoutDeploying() {
    if (!inspectData || isInspecting) {
      setDeployError("Inspect a repository before saving.");
      return;
    }
    if (manualValidationError) {
      setDeployError(manualValidationError);
      return;
    }
    setIsSavingOnly(true);
    setDeployError(null);
    try {
      const { project } = await createConfiguredProject();
      navigate(`/projects/${project.id}`);
    } catch (err) {
      setDeployError(
        err instanceof Error ? err.message : "Failed to save project configuration."
      );
    } finally {
      setIsSavingOnly(false);
    }
  }

  async function handleDeploySubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!inspectData || isInspecting) {
      setDeployError("Inspect a repository before deploying.");
      return;
    }
    if (subdomainCheck && !subdomainCheck.available) {
      setDeployError(
        subdomainCheck.reason || "Selected subdomain is unavailable."
      );
      return;
    }
    if (manualValidationError) {
      setDeployError(manualValidationError);
      return;
    }

    setIsDeploying(true);
    setDeployError(null);
    try {
      const {
        project,
        serviceInputs,
        effectiveInstall,
        effectiveBuild,
        effectiveStart,
        effectiveOutput,
        effectiveDockerfile,
        effectivePort,
        effectiveHc,
      } = await createConfiguredProject();
      const dep = await triggerProjectDeploy(project.id, {
        subdomain: subdomain.trim() || undefined,
        branch: branch || inspectData.default_branch,
        service_type: serviceInputs.length >= 2 ? undefined : serviceType,
        deploy_mode: "manual",
        runtime,
        root_dir: rootDir || ".",
        root_directory: rootDir || ".",
        framework_preset: frameworkPreset,
        install_cmd: effectiveInstall || undefined,
        install_command: effectiveInstall || undefined,
        build_cmd: effectiveBuild || undefined,
        build_command: effectiveBuild || undefined,
        start_cmd: effectiveStart || undefined,
        start_command: effectiveStart || undefined,
        output_dir: effectiveOutput || undefined,
        output_directory: effectiveOutput || undefined,
        dockerfile_path: runtime === "dockerfile" ? effectiveDockerfile : undefined,
        app_port: effectivePort,
        healthcheck_path: effectiveHc,
        source_mode: "git",
        hosting_mode: scaleToZero ? "scale_to_zero" : "always_on",
        idle_sleep_minutes: 15,
        manual_config: manualDraftToConfig(manualDraft),
        release_command: releaseCommand.trim() || undefined,
        auto_deploy: false,
        auto_deploy_on_push: false,
        scale_to_zero:
          serviceInputs.length >= 2
            ? (serviceInputs.some((s) => s.service_type === "web") ? scaleToZero : false)
            : (serviceType === "web" ? scaleToZero : false),
        enable_data_volume:
          serviceInputs.length >= 2
            ? enableDataVolume
            : (serviceType === "static" ? false : enableDataVolume),
        attach_managed_pg: attachManagedPg,
        attach_managed_redis: attachManagedRedis,
        services: serviceInputs.length >= 2 ? serviceInputs : undefined,
        strip_amd64_platform: stripAmd64Platform || undefined,
        async_mode: true,
      });
      const releaseId = dep.releases?.[0]?.id || dep.active_release_id || dep.id;
      navigate(`/projects/${project.id}/deployments/${releaseId}`);
    } catch (err) {
      setDeployError(
        err instanceof Error ? err.message : "Failed to start deployment."
      );
    } finally {
      setIsDeploying(false);
    }
  }

  return (
    <div className="min-h-screen bg-[#FFFFFF] text-[#111827]">
      <header className="sticky top-0 z-30 h-12 border-b border-[#E5E7EB] bg-[#FFFFFF]">
        <div className="mx-auto flex h-full max-w-4xl items-center justify-between px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-2.5">
            <Link
              href="/"
              className="inline-flex shrink-0 items-center rounded px-1 py-1 hover:bg-[#F1F5F9]"
            >
              <BrandLogo />
            </Link>
            <span className="text-[#CBD5E1]">/</span>
            <Link
              href="/dashboard"
              className="text-xs font-medium text-[#64748B] hover:text-[#111827]"
            >
              Projects
            </Link>
            <span className="text-[#CBD5E1]">/</span>
            <span className="truncate text-xs font-semibold text-[#111827]">
              Configure &amp; Deploy
            </span>
          </div>

          <AccountMenu
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
            nextPath="/new"
            compact
          />
        </div>
      </header>

      <main className="mx-auto max-w-4xl px-4 py-8 sm:px-6">
        <div className="mb-6 flex items-center justify-between gap-3">
          <div>
            <Link
              href="/dashboard"
              className="inline-flex items-center gap-1 text-xs font-medium text-[#64748B] hover:text-[#111827]"
            >
              <ArrowLeft className="h-3 w-3" />
              <span>Back to Projects</span>
            </Link>
            <h1 className="mt-2 text-xl font-semibold tracking-tight text-[#111827]">
              You&apos;re almost done.
            </h1>
            <p className="mt-1 text-xs text-[#64748B]">
              Configure manual build settings, environment variables, and custom
              production domain before launching.
            </p>
          </div>
        </div>

        {/* Repository Picker / Inspector Header */}
        <section className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex min-w-0 flex-1 items-center gap-2">
              <FolderGit2 className="h-4 w-4 shrink-0 text-[#0891B2]" />
              {inspectData ? (
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="truncate font-mono text-xs font-semibold text-[#111827]">
                      {inspectData.full_name}
                    </span>
                    <span className="rounded border border-[#E5E7EB] bg-white px-1.5 py-0.5 text-[10px] font-medium text-[#64748B]">
                      {inspectData.private ? "Private" : "Public"}
                    </span>
                    {inspectData.has_prisma && (
                      <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                        Prisma detected
                      </span>
                    )}
                    {inspectData.uses_sqlite && (
                      <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                        SQLite detected
                      </span>
                    )}
                  </div>
                </div>
              ) : (
                <div className="flex flex-1 items-center gap-2">
                  <input
                    type="text"
                    value={repoInput}
                    onChange={(e) => setRepoInput(e.target.value)}
                    placeholder="owner/repository"
                    aria-label="GitHub repository full name"
                    className="h-8 flex-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none"
                  />
                  <button
                    type="button"
                    disabled={isInspecting || !repoInput.trim()}
                    onClick={() => void runInspect(repoInput)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937] disabled:opacity-50"
                  >
                    {isInspecting ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <RefreshCw className="h-3.5 w-3.5" />
                    )}
                    <span>Inspect</span>
                  </button>
                </div>
              )}
            </div>

            {inspectData && (
              <div className="flex items-center gap-2">
                <div className="inline-flex items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-2 py-1">
                  <GitBranch className="h-3 w-3 text-[#64748B]" />
                  <select
                    aria-label="Production branch"
                    value={branch}
                    disabled={isInspecting}
                    onChange={(e) => {
                      const nextBranch = e.target.value;
                      setBranch(nextBranch);
                      void runInspect(
                        inspectData.full_name,
                        nextBranch,
                        rootDir
                      );
                    }}
                    className="bg-transparent font-mono text-xs text-[#111827] focus:outline-none"
                  >
                    {inspectData.branches.map((b) => (
                      <option key={b} value={b}>
                        {b}
                      </option>
                    ))}
                  </select>
                </div>
                <button
                  type="button"
                  disabled={isInspecting}
                  onClick={() =>
                    void runInspect(inspectData.full_name, branch, rootDir)
                  }
                  aria-label="Re-inspect repository"
                  className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-[#E5E7EB] bg-white text-[#64748B] hover:text-[#111827] disabled:opacity-50"
                >
                  <RefreshCw
                    className={`h-3 w-3 ${isInspecting ? "animate-spin" : ""}`}
                  />
                </button>
              </div>
            )}
          </div>

          {inspectError && (
            <div className="mt-3 flex items-center gap-2 rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span>{inspectError}</span>
            </div>
          )}
        </section>

        {isInspecting && !inspectData ? (
          <div className="mt-6 rounded-lg border border-[#E5E7EB] bg-white p-6">
            <div className="flex items-center gap-2 text-xs text-[#64748B]">
              <Loader2 className="h-4 w-4 animate-spin text-[#0891B2]" />
              <span>Inspecting repository tree and manifests...</span>
            </div>
          </div>
        ) : inspectData ? (
          <form onSubmit={(e) => void handleDeploySubmit(e)} className="mt-6 space-y-5">
            {/* 100% Manual Deterministic Build Banner */}
            <div className="rounded-lg border border-[#E5E7EB] bg-white p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="inline-flex items-center rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-wide text-[#0E7490]">
                      Deterministic Manual Mode
                    </span>
                    <span className="text-xs font-semibold text-[#111827]">
                      Explicit Command &amp; Runtime Execution
                    </span>
                  </div>
                  <p className="mt-1 text-[11px] text-[#64748B]">
                    Builds directly from your configured runtime, install/build/start commands, and pre-warmed base images. Suggestions below pre-fill editable fields—nothing is auto-detected behind your back.
                  </p>
                </div>
              </div>
            </div>

            {/* Core Project & Domain Configuration */}
            <div className="rounded-lg border border-[#E5E7EB] bg-white p-5 space-y-4">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="deploy-project-name"
                    className="block text-xs font-medium text-[#111827]"
                  >
                    Project Name
                  </label>
                  <input
                    id="deploy-project-name"
                    type="text"
                    required
                    value={projectName}
                    onChange={(e) => {
                      setProjectNameTouched(true);
                      setProjectName(e.target.value);
                    }}
                    className="mt-1.5 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none"
                  />
                </div>

                <div>
                  <label
                    htmlFor="deploy-subdomain"
                    className="block text-xs font-medium text-[#111827]"
                  >
                    Production Subdomain
                  </label>
                  <div className="mt-1.5 flex h-8 items-center overflow-hidden rounded-md border border-[#E5E7EB] bg-white focus-within:border-[#0891B2]">
                    <input
                      id="deploy-subdomain"
                      type="text"
                      value={subdomain}
                      onChange={(e) => {
                        setSubdomainTouched(true);
                        setSubdomain(
                          e.target.value.toLowerCase().replace(/[^a-z0-9-]/g, "")
                        );
                      }}
                      placeholder="my-app"
                      className="h-full min-w-0 flex-1 bg-white px-2.5 font-mono text-xs text-[#111827] focus:outline-none"
                    />
                    <span className="border-l border-[#E5E7EB] bg-[#F8FAFC] px-2.5 py-1.5 font-mono text-[11px] text-[#64748B]">
                      .{subdomainCheck?.domain.split(".").slice(1).join(".") || "branchbox.tech"}
                    </span>
                  </div>
                  <div className="mt-1 min-h-[16px] text-[11px]">
                    {subdomain.trim().length < 2 ? null : checkingSubdomain ? (
                      <span className="text-[#64748B]">Checking availability...</span>
                    ) : subdomainCheck ? (
                      subdomainCheck.available ? (
                        <span className="inline-flex items-center gap-1 text-[#15803D]">
                          <Check className="h-3 w-3" />
                          <span>{subdomainCheck.domain} is available</span>
                        </span>
                      ) : (
                        <span className="text-[#DC2626]">
                          {subdomainCheck.reason || "Subdomain unavailable"}
                        </span>
                      )
                    ) : null}
                  </div>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="deploy-framework"
                    className="block text-xs font-medium text-[#111827]"
                  >
                    Framework Preset
                  </label>
                  <select
                    id="deploy-framework"
                    value={frameworkPreset}
                    onChange={(e) => setFrameworkPreset(e.target.value)}
                    className="mt-1.5 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none"
                  >
                    {FRAMEWORK_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label
                    htmlFor="deploy-root-dir"
                    className="block text-xs font-medium text-[#111827]"
                  >
                    Root Directory
                  </label>
                  <select
                    id="deploy-root-dir"
                    value={rootDir}
                    disabled={isInspecting}
                    onChange={(e) => {
                      const nextRoot = e.target.value;
                      setRootDir(nextRoot);
                      void runInspect(inspectData.full_name, branch, nextRoot);
                    }}
                    className="mt-1.5 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none"
                  >
                    {inspectData.candidate_roots.map((cand) => (
                      <option key={cand.path} value={cand.path}>
                        {cand.label}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              {/* Service Type Selector (single-service) OR Multi-Service Editor */}
              <div className="border-t border-[#E5E7EB] pt-4">
                {services.length >= 2 ? (
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Layers className="h-3.5 w-3.5 text-[#0891B2]" />
                        <span className="text-xs font-semibold text-[#111827]">
                          Multi-Service Architecture ({services.length} services)
                        </span>
                        {inspectData.compose_detected && (
                          <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                            Compose detected
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() =>
                          setServices((prev) => [
                            ...prev,
                            {
                              id: `svc-${Date.now()}-${prev.length}`,
                              name: `service-${prev.length + 1}`,
                              root_dir: ".",
                              service_type: "worker",
                              route_prefix: "",
                              framework_preset: "generic",
                              install_cmd: "",
                              build_cmd: "",
                              start_cmd: "",
                              output_dir: "",
                              release_command: "",
                              detected_port: null,
                            },
                          ])
                        }
                        className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2 text-[11px] font-medium text-[#111827] hover:border-[#0891B2]"
                      >
                        <Plus className="h-3 w-3" />
                        <span>Add Service</span>
                      </button>
                    </div>

                    <div className="space-y-2">
                      {services.map((svc, idx) => (
                        <div
                          key={svc.id}
                          className="grid grid-cols-1 gap-2 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-2.5 sm:grid-cols-12 items-center"
                        >
                          <div className="sm:col-span-3">
                            <label className="block text-[10px] font-medium text-[#64748B]">
                              Service Name
                            </label>
                            <input
                              type="text"
                              aria-label={`Service name ${idx + 1}`}
                              value={svc.name}
                              onChange={(e) => {
                                const val = e.target.value.toLowerCase().replace(/[^a-z0-9-]/g, "");
                                setServices((prev) =>
                                  prev.map((row) => (row.id === svc.id ? { ...row, name: val } : row))
                                );
                              }}
                              className="mt-0.5 h-7 w-full rounded border border-[#E5E7EB] bg-white px-2 font-mono text-xs text-[#111827]"
                            />
                          </div>
                          <div className="sm:col-span-3">
                            <label className="block text-[10px] font-medium text-[#64748B]">
                              Root Dir
                            </label>
                            <input
                              type="text"
                              aria-label={`Root directory for ${svc.name || idx + 1}`}
                              value={svc.root_dir}
                              onChange={(e) => {
                                const val = e.target.value;
                                setServices((prev) =>
                                  prev.map((row) => (row.id === svc.id ? { ...row, root_dir: val } : row))
                                );
                              }}
                              className="mt-0.5 h-7 w-full rounded border border-[#E5E7EB] bg-white px-2 font-mono text-xs text-[#111827]"
                            />
                          </div>
                          <div className="sm:col-span-3">
                            <label className="block text-[10px] font-medium text-[#64748B]">
                              Type
                            </label>
                            <select
                              aria-label={`Service type for ${svc.name || idx + 1}`}
                              value={svc.service_type}
                              onChange={(e) => {
                                const nextT = e.target.value as ServiceType;
                                setServices((prev) =>
                                  prev.map((row) =>
                                    row.id === svc.id
                                      ? {
                                          ...row,
                                          service_type: nextT,
                                          route_prefix:
                                            nextT === "worker"
                                              ? ""
                                              : row.route_prefix || (idx === 0 ? "/" : `/${row.name}`),
                                        }
                                      : row
                                  )
                                );
                              }}
                              className="mt-0.5 h-7 w-full rounded border border-[#E5E7EB] bg-white px-2 text-xs text-[#111827]"
                            >
                              <option value="web">Web Service</option>
                              <option value="static">Static Site</option>
                              <option value="worker">Worker</option>
                            </select>
                          </div>
                          <div className="sm:col-span-2">
                            <label className="block text-[10px] font-medium text-[#64748B]">
                              Route Prefix
                            </label>
                            <input
                              type="text"
                              disabled={svc.service_type === "worker"}
                              aria-label={`Route prefix for ${svc.name || idx + 1}`}
                              value={svc.service_type === "worker" ? "" : svc.route_prefix}
                              placeholder={svc.service_type === "worker" ? "Internal only" : "/"}
                              onChange={(e) => {
                                const val = e.target.value;
                                setServices((prev) =>
                                  prev.map((row) => (row.id === svc.id ? { ...row, route_prefix: val } : row))
                                );
                              }}
                              className="mt-0.5 h-7 w-full rounded border border-[#E5E7EB] bg-white px-2 font-mono text-xs text-[#111827] disabled:bg-[#F1F5F9]"
                            />
                          </div>
                          <div className="sm:col-span-1 flex justify-end pt-3">
                            <button
                              type="button"
                              aria-label={`Remove service ${svc.name || idx + 1}`}
                              onClick={() =>
                                setServices((prev) => prev.filter((row) => row.id !== svc.id))
                              }
                              className="inline-flex h-7 w-7 items-center justify-center rounded border border-[#E5E7EB] bg-white text-[#64748B] hover:border-[#FCA5A5] hover:text-[#DC2626]"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                    <p className="text-[11px] text-[#64748B]">
                      All services share private network DNS (e.g.{" "}
                      <code className="font-mono text-[#111827]">http://api:&lt;port&gt;</code>) and one public origin domain. Unchanged services reuse cached images automatically.
                    </p>
                  </div>
                ) : (
                  <>
                    <div className="flex items-center justify-between gap-2">
                      <span className="block text-xs font-medium text-[#111827]">
                        Service Type
                      </span>
                      <button
                        type="button"
                        onClick={() =>
                          setServices([
                            {
                              id: "svc-0-web",
                              name: "web",
                              root_dir: rootDir || ".",
                              service_type: serviceType,
                              route_prefix: serviceType === "worker" ? "" : "/",
                              framework_preset: frameworkPreset,
                              install_cmd: installCmd,
                              build_cmd: buildCmd,
                              start_cmd: startCmd,
                              output_dir: outputDir,
                              release_command: releaseCommand,
                              detected_port: null,
                            },
                            {
                              id: "svc-1-api",
                              name: "api",
                              root_dir: "apps/api",
                              service_type: "web",
                              route_prefix: "/api",
                              framework_preset: "generic",
                              install_cmd: "",
                              build_cmd: "",
                              start_cmd: "",
                              output_dir: "",
                              release_command: "",
                              detected_port: null,
                            },
                          ])
                        }
                        className="text-[11px] font-medium text-[#0891B2] hover:underline"
                      >
                        + Multi-service mode
                      </button>
                    </div>
                    <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-3">
                      {(
                        [
                          {
                            value: "web",
                            label: "Web Service",
                            desc: "HTTP server / API in gVisor",
                            icon: Globe,
                          },
                          {
                            value: "static",
                            label: "Static Site",
                            desc: "Shared Nginx CDN (0 idle RAM)",
                            icon: HardDrive,
                          },
                          {
                            value: "worker",
                            label: "Background Worker",
                            desc: "Bot / queue process (Always-On)",
                            icon: Cpu,
                          },
                        ] as const
                      ).map((opt) => {
                        const Icon = opt.icon;
                        const active = serviceType === opt.value;
                        return (
                          <button
                            key={opt.value}
                            type="button"
                            aria-pressed={active}
                            onClick={() => {
                              setServiceType(opt.value);
                              if (opt.value === "static") {
                                setRuntime("static");
                              } else if (runtime === "static") {
                                setRuntime("node20");
                              }
                            }}
                            className={`flex items-start gap-2.5 rounded-md border p-2.5 text-left transition-colors ${
                              active
                                ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                                : "border-[#E5E7EB] bg-white text-[#111827] hover:bg-[#F8FAFC]"
                            }`}
                          >
                            <Icon
                              className={`mt-0.5 h-3.5 w-3.5 shrink-0 ${
                                active ? "text-[#0891B2]" : "text-[#64748B]"
                              }`}
                            />
                            <div className="min-w-0">
                              <div className="text-xs font-semibold">{opt.label}</div>
                              <div className="text-[11px] text-[#64748B]">
                                {opt.desc}
                              </div>
                            </div>
                          </button>
                        );
                      })}
                    </div>
                    {serviceType === "static" && (
                      <p className="mt-2 text-[11px] text-[#0E7490]">
                        Static sites serve prebuilt assets from BranchBox&apos;s shared Nginx host with 0 per-app container RAM.
                      </p>
                    )}
                    {serviceType === "worker" && (
                      <p className="mt-2 text-[11px] text-[#64748B]">
                        Background workers run Always-On inside an isolated gVisor container with no public HTTP route.
                      </p>
                    )}
                  </>
                )}
              </div>
            </div>

            {/* Preflight Scanner Warnings & Missing Env Vars */}
            {(() => {
              const filledKeys = new Set(
                envRows
                  .filter((r) => r.key.trim() && r.value.trim() !== "")
                  .map((r) => r.key.trim())
              );
              const missingHints = (inspectData.missing_env_vars || []).filter(
                (h) => !filledKeys.has(h.key)
              );
              const warnings = (inspectData.preflight_warnings || []).filter(
                (w) => !(w.kind === "missing_env" && w.key && filledKeys.has(w.key))
              );
              if (missingHints.length === 0 && warnings.length === 0 && !inspectData.has_amd64_platform) {
                return null;
              }
              return (
                <div className="rounded-lg border border-[#FCD34D] bg-[#FFFBEB] p-4 space-y-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-xs font-semibold text-[#92400E]">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-[#D97706]" />
                      <span>Preflight Scanner</span>
                    </div>
                    <span className="font-mono text-[11px] text-[#B45309]">
                      {missingHints.length} missing env · {warnings.filter((w) => w.kind !== "missing_env").length} code checks
                    </span>
                  </div>

                  {missingHints.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[#92400E]">
                      <span className="font-medium">Unset keys referenced in code:</span>
                      {missingHints.map((hint) => (
                        <button
                          key={hint.key}
                          type="button"
                          onClick={() => setEnvSectionOpen(true)}
                          className="rounded border border-[#F59E0B] bg-white px-1.5 py-0.5 font-mono text-[11px] font-medium text-[#B45309] hover:bg-[#FEF3C7]"
                        >
                          {hint.key}
                        </button>
                      ))}
                    </div>
                  )}

                  {warnings
                    .filter((w) => w.kind !== "missing_env")
                    .map((w, idx) => (
                      <div
                        key={`${w.kind}-${w.file || ""}-${w.line || idx}`}
                        className="flex flex-wrap items-start gap-2 rounded border border-[#FDE68A] bg-white px-2.5 py-1.5 text-[11px] text-[#78350F]"
                      >
                        {w.file && (
                          <span className="rounded bg-[#FEF3C7] px-1.5 py-0.5 font-mono text-[10px] font-semibold text-[#92400E]">
                            {w.file}
                            {w.line ? `:${w.line}` : ""}
                          </span>
                        )}
                        <span className="flex-1">{w.message}</span>
                      </div>
                    ))}

                  {inspectData.has_amd64_platform && (
                    <label className="flex cursor-pointer items-center gap-2 pt-1 text-xs font-medium text-[#92400E]">
                      <input
                        type="checkbox"
                        checked={stripAmd64Platform}
                        onChange={(e) => setStripAmd64Platform(e.target.checked)}
                        className="h-3.5 w-3.5 rounded border-[#D97706] text-[#0891B2]"
                      />
                      <span>
                        Strip <code className="font-mono">--platform=linux/amd64</code> for native ARM64 build
                      </span>
                    </label>
                  )}
                </div>
              );
            })()}

            {/* Manual Build, Runtime & Execution Configuration */}
            <div className="space-y-4">
              <ManualDeployConfigForm
                title="Manual Build & Runtime Configuration"
                value={manualDraft}
                onChange={handleManualDraftChange}
                showBranch={false}
                showSourceMode={false}
                showEnvVars={false}
                validationError={manualValidationError}
              />

              <div className="rounded-lg border border-[#E5E7EB] bg-white p-4">
                <label
                  htmlFor="deploy-release-cmd"
                  className="block text-[11px] font-medium text-[#64748B]"
                >
                  Pre-Cutover Release Command (Database Migrations)
                </label>
                <input
                  id="deploy-release-cmd"
                  type="text"
                  value={releaseCommand}
                  onChange={(e) => setReleaseCommand(e.target.value)}
                  placeholder="Optional (e.g. npx prisma migrate deploy / alembic upgrade head)"
                  className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none"
                />
              </div>
            </div>

            {/* Collapsible Environment Variables */}
            <div className="overflow-hidden rounded-lg border border-[#E5E7EB] bg-white">
              <div className="flex items-center justify-between px-5 py-3.5 hover:bg-[#F8FAFC]">
                <button
                  type="button"
                  onClick={() => setEnvSectionOpen((prev) => !prev)}
                  className="flex flex-1 items-center gap-2 text-left"
                >
                  {envSectionOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 text-[#64748B]" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 text-[#64748B]" />
                  )}
                  <span className="text-xs font-semibold text-[#111827]">
                    Environment Variables
                  </span>
                  {inspectData.env_example_keys.length > 0 && (
                    <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                      {inspectData.env_example_keys.length} from .env.example
                    </span>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setEnvSectionOpen(true);
                    setShowPasteModal((prev) => !prev);
                  }}
                  className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2 text-[11px] font-medium text-[#111827] hover:border-[#0891B2]"
                >
                  <ClipboardPaste className="h-3 w-3 text-[#64748B]" />
                  <span>Paste .env</span>
                </button>
              </div>

              {envSectionOpen && (
                <div className="border-t border-[#E5E7EB] p-5 space-y-3">
                  {showPasteModal && (
                    <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-3 space-y-2">
                      <label
                        htmlFor="paste-dotenv-textarea"
                        className="block text-[11px] font-medium text-[#111827]"
                      >
                        Paste <code className="font-mono">.env</code> contents
                        (encrypted at rest after submit)
                      </label>
                      <textarea
                        id="paste-dotenv-textarea"
                        rows={4}
                        value={pasteText}
                        onChange={(e) => setPasteText(e.target.value)}
                        placeholder={"DATABASE_URL=postgresql://...\nOPENAI_API_KEY=sk-..."}
                        className="w-full rounded-md border border-[#E5E7EB] bg-white p-2 font-mono text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none"
                      />
                      <div className="flex items-center justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => setShowPasteModal(false)}
                          className="h-7 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs text-[#64748B]"
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          onClick={handleApplyDotEnvPaste}
                          className="h-7 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937]"
                        >
                          Parse &amp; Add Variables
                        </button>
                      </div>
                    </div>
                  )}

                  {pasteFeedback && (
                    <p className="text-[11px] text-[#0E7490]">{pasteFeedback}</p>
                  )}

                  {envRows.length === 0 ? (
                    <p className="text-xs text-[#64748B]">
                      No runtime variables added yet. Variables are encrypted with
                      AES/Fernet before storage.
                    </p>
                  ) : (
                    <div className="space-y-2">
                      {envRows.map((row) => {
                        const revealed = Boolean(revealedIds[row.id]);
                        const isMissingDetected =
                          row.value.trim() === "" &&
                          (inspectData.missing_env_vars || []).some(
                            (h) => h.key === row.key.trim()
                          );
                        return (
                          <div
                            key={row.id}
                            className="flex flex-wrap items-center gap-2"
                          >
                            <input
                              type="text"
                              value={row.key}
                              onChange={(e) =>
                                handleUpdateEnvRow(row.id, {
                                  key: e.target.value.toUpperCase(),
                                })
                              }
                              placeholder="KEY_NAME"
                              aria-label="Variable key"
                              className={`h-8 w-44 sm:w-52 rounded-md border px-2.5 font-mono text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none ${
                                isMissingDetected
                                  ? "border-[#F59E0B] bg-[#FFFBEB]"
                                  : "border-[#E5E7EB] bg-white"
                              }`}
                            />
                            <div className="relative flex-1 min-w-[180px]">
                              <input
                                type={row.isSecret && !revealed ? "password" : "text"}
                                value={row.value}
                                onChange={(e) =>
                                  handleUpdateEnvRow(row.id, {
                                    value: e.target.value,
                                  })
                                }
                                placeholder={
                                  isMissingDetected
                                    ? "Detected in code — value required"
                                    : row.required
                                      ? "Required value"
                                      : "Value"
                                }
                                aria-label={`Value for ${row.key || "variable"}`}
                                className={`h-8 w-full rounded-md border pl-2.5 pr-8 font-mono text-xs text-[#111827] focus:border-[#0891B2] focus:outline-none ${
                                  isMissingDetected
                                    ? "border-[#F59E0B] bg-[#FFFBEB]"
                                    : "border-[#E5E7EB] bg-white"
                                }`}
                              />
                              {row.isSecret && (
                                <button
                                  type="button"
                                  aria-label={revealed ? "Hide value" : "Show value"}
                                  onClick={() =>
                                    setRevealedIds((prev) => ({
                                      ...prev,
                                      [row.id]: !prev[row.id],
                                    }))
                                  }
                                  className="absolute right-2 top-1/2 -translate-y-1/2 text-[#64748B] hover:text-[#111827]"
                                >
                                  {revealed ? (
                                    <EyeOff className="h-3.5 w-3.5" />
                                  ) : (
                                    <Eye className="h-3.5 w-3.5" />
                                  )}
                                </button>
                              )}
                            </div>
                            <button
                              type="button"
                              aria-label={`Remove ${row.key || "variable"}`}
                              onClick={() => handleRemoveEnvRow(row.id)}
                              className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-white text-[#64748B] hover:border-[#FCA5A5] hover:text-[#DC2626]"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  )}

                  <button
                    type="button"
                    onClick={handleAddEnvRow}
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
                  >
                    <Plus className="h-3 w-3" />
                    <span>Add Variable</span>
                  </button>
                </div>
              )}
            </div>

            {/* Managed Databases & Cache */}
            <div className="rounded-lg border border-[#E5E7EB] bg-white p-4 space-y-2.5">
              <div className="flex items-center gap-2 text-xs font-semibold text-[#111827]">
                <Database className="h-3.5 w-3.5 text-[#0891B2]" />
                <span>Managed Databases &amp; Cache</span>
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="flex cursor-pointer items-start gap-2.5 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-3 hover:border-[#0891B2]">
                  <input
                    type="checkbox"
                    checked={attachManagedPg}
                    onChange={(e) => setAttachManagedPg(e.target.checked)}
                    className="mt-0.5 h-3.5 w-3.5 rounded border-[#CBD5E1] text-[#0891B2]"
                  />
                  <div className="min-w-0 text-xs">
                    <div className="flex flex-wrap items-center gap-1.5 font-medium text-[#111827]">
                      <span>Attach Managed Postgres</span>
                      {inspectData.needs_postgres && (
                        <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                          Detected
                        </span>
                      )}
                    </div>
                    <p className="mt-0.5 text-[11px] text-[#64748B]">
                      Provisions isolated DB + <code className="font-mono">DATABASE_URL</code> via PgBouncer.
                    </p>
                  </div>
                </label>

                <label className="flex cursor-pointer items-start gap-2.5 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-3 hover:border-[#0891B2]">
                  <input
                    type="checkbox"
                    checked={attachManagedRedis}
                    onChange={(e) => setAttachManagedRedis(e.target.checked)}
                    className="mt-0.5 h-3.5 w-3.5 rounded border-[#CBD5E1] text-[#0891B2]"
                  />
                  <div className="min-w-0 text-xs">
                    <div className="flex flex-wrap items-center gap-1.5 font-medium text-[#111827]">
                      <span>Attach Managed Redis</span>
                      {inspectData.needs_redis && (
                        <span className="rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0E7490]">
                          Detected
                        </span>
                      )}
                    </div>
                    <p className="mt-0.5 text-[11px] text-[#64748B]">
                      Provisions ACL-scoped Redis keyspace + <code className="font-mono">REDIS_URL</code>.
                    </p>
                  </div>
                </label>
              </div>
            </div>

            {/* Runtime Options & Auto-Deploy */}
            <div className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-4 flex flex-wrap items-center justify-between gap-4">
              <div className="flex flex-wrap items-center gap-5">
                {serviceType === "web" ? (
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-[#111827]">
                    <input
                      type="checkbox"
                      checked={scaleToZero}
                      onChange={(e) => setScaleToZero(e.target.checked)}
                      className="h-3.5 w-3.5 rounded border-[#CBD5E1] text-[#0891B2]"
                    />
                    <span>Scale-to-Zero after idle (15m)</span>
                  </label>
                ) : (
                  <span className="inline-flex items-center gap-1.5 rounded border border-[#E5E7EB] bg-white px-2 py-1 text-[11px] font-medium text-[#64748B]">
                    {serviceType === "static"
                      ? "Shared Static Host (0 idle RAM)"
                      : "Always-On Worker"}
                  </span>
                )}

                {serviceType !== "static" && (
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-[#111827]">
                    <input
                      type="checkbox"
                      checked={enableDataVolume}
                      onChange={(e) => setEnableDataVolume(e.target.checked)}
                      className="h-3.5 w-3.5 rounded border-[#CBD5E1] text-[#0891B2]"
                    />
                    <span>
                      Persistent <code className="font-mono">/data</code> volume
                      {inspectData.uses_sqlite && (
                        <span className="ml-1 text-[11px] text-[#0E7490]">
                          (auto-sets SQLite DB path)
                        </span>
                      )}
                    </span>
                  </label>
                )}

                <span className="inline-flex items-center rounded border border-[#E5E7EB] bg-white px-2 py-1 font-mono text-[10.5px] text-[#64748B]">
                  Manual deploy trigger only
                </span>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={isDeploying || isSavingOnly}
                  onClick={() => void handleSaveWithoutDeploying()}
                  className="inline-flex h-9 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-4 text-xs font-medium text-[#111827] hover:bg-[#F1F5F9] disabled:opacity-50"
                >
                  {isSavingOnly ? (
                    <>
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      <span>Saving...</span>
                    </>
                  ) : (
                    <span>Save Project</span>
                  )}
                </button>

                <button
                  type="submit"
                  disabled={
                    isDeploying ||
                    isSavingOnly ||
                    Boolean(manualValidationError) ||
                    (serviceType !== "worker" &&
                      Boolean(subdomainCheck && !subdomainCheck.available))
                  }
                  className="inline-flex h-9 items-center gap-2 rounded-md bg-[#111827] px-5 text-xs font-semibold text-white hover:bg-[#1F2937] disabled:opacity-50"
                >
                  {isDeploying ? (
                    <>
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      <span>Starting Deployment...</span>
                    </>
                  ) : (
                    <>
                      <Rocket className="h-3.5 w-3.5" />
                      <span>Save &amp; Deploy</span>
                    </>
                  )}
                </button>
              </div>
            </div>

            {deployError && (
              <div className="rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
                {deployError}
              </div>
            )}
          </form>
        ) : null}
      </main>
    </div>
  );
}
