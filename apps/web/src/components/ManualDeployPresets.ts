import type {
  HostingMode,
  ManualDeployConfig,
  ManualRuntime,
  SessionOverrides,
  SourceMode,
} from "./types";

export interface ManualDeployPreset {
  id: string;
  label: string;
  runtime: ManualRuntime;
  install_command: string;
  build_command: string;
  start_command: string;
  output_directory: string;
  dockerfile_path: string;
  app_port: number;
  healthcheck_path: string;
}

export interface ManualEnvRowDraft {
  id: string;
  key: string;
  value: string;
}

export interface ManualDeployConfigDraft {
  runtime: ManualRuntime;
  branch: string;
  source_mode: SourceMode;
  hosting_mode: HostingMode;
  idle_sleep_minutes: string;
  root_directory: string;
  install_command: string;
  build_command: string;
  start_command: string;
  output_directory: string;
  dockerfile_path: string;
  app_port: string;
  healthcheck_path: string;
  env_rows: ManualEnvRowDraft[];
  bulk_env_text?: string;
}

export const MANUAL_RUNTIME_OPTIONS: Array<{
  value: ManualRuntime;
  label: string;
}> = [
  { value: "node20", label: "Node 20 (branchbox-base-node20)" },
  { value: "python312", label: "Python 3.12 (branchbox-base-python-ml)" },
  { value: "polyglot", label: "Polyglot Node + Python (branchbox-base-polyglot)" },
  { value: "static", label: "Static Site (Shared Nginx Host)" },
  { value: "dockerfile", label: "Custom Dockerfile" },
];

export const MANUAL_DEPLOY_PRESETS: ManualDeployPreset[] = [
  {
    id: "streamlit",
    label: "Streamlit / Python ML",
    runtime: "python312",
    install_command: "pip install --no-cache-dir -r requirements.txt",
    build_command: "",
    start_command:
      "streamlit run app.py --server.port $PORT --server.address 0.0.0.0 --server.headless true",
    output_directory: "",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/_stcore/health",
  },
  {
    id: "fastapi",
    label: "FastAPI",
    runtime: "python312",
    install_command: "pip install --no-cache-dir -r requirements.txt",
    build_command: "",
    start_command: "uvicorn main:app --host 0.0.0.0 --port $PORT",
    output_directory: "",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
  {
    id: "flask",
    label: "Flask",
    runtime: "python312",
    install_command: "pip install --no-cache-dir -r requirements.txt",
    build_command: "",
    start_command: "python app.py",
    output_directory: "",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
  {
    id: "nextjs",
    label: "Next.js",
    runtime: "node20",
    install_command: "npm ci || npm install",
    build_command: "npm run build",
    start_command: "npm run start -- -H 0.0.0.0 -p $PORT",
    output_directory: "",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
  {
    id: "vite-static",
    label: "Vite / Static",
    runtime: "static",
    install_command: "npm ci || npm install",
    build_command: "npm run build",
    start_command: "",
    output_directory: "dist",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
  {
    id: "plain-html",
    label: "Plain HTML",
    runtime: "static",
    install_command: "",
    build_command: "",
    start_command: "",
    output_directory: ".",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
  {
    id: "node-api",
    label: "Node API",
    runtime: "node20",
    install_command: "npm ci || npm install",
    build_command: "",
    start_command: "npm start",
    output_directory: "",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
  {
    id: "dockerfile",
    label: "Custom Dockerfile",
    runtime: "dockerfile",
    install_command: "",
    build_command: "",
    start_command: "",
    output_directory: "",
    dockerfile_path: "Dockerfile",
    app_port: 3000,
    healthcheck_path: "/",
  },
];

export function inferManualRuntimeFromInspect(params: {
  framework?: string | null;
  service_type?: string | null;
  has_dockerfile?: boolean;
}): ManualRuntime {
  const fw = (params.framework || "").toLowerCase();
  if (params.service_type === "static" || ["vite", "cra", "static"].includes(fw)) {
    return "static";
  }
  if (["fastapi", "flask", "django", "streamlit", "python"].includes(fw)) {
    return "python312";
  }
  if (fw === "dockerfile" && params.has_dockerfile) {
    return "dockerfile";
  }
  return "node20";
}

export function createManualDraftFromPreset(
  preset: ManualDeployPreset,
  overrides?: Partial<ManualDeployConfigDraft>
): ManualDeployConfigDraft {
  return {
    runtime: preset.runtime,
    branch: overrides?.branch ?? "main",
    source_mode: overrides?.source_mode ?? "git",
    hosting_mode: overrides?.hosting_mode ?? "scale_to_zero",
    idle_sleep_minutes: overrides?.idle_sleep_minutes ?? "15",
    root_directory: overrides?.root_directory ?? ".",
    install_command: preset.install_command,
    build_command: preset.build_command,
    start_command: preset.start_command,
    output_directory: preset.output_directory,
    dockerfile_path: preset.dockerfile_path || "Dockerfile",
    app_port: String(overrides?.app_port ?? preset.app_port),
    healthcheck_path: overrides?.healthcheck_path ?? preset.healthcheck_path,
    env_rows: overrides?.env_rows ?? [],
    bulk_env_text: overrides?.bulk_env_text ?? "",
  };
}

export function createEmptyManualDraft(
  initial?: Partial<ManualDeployConfig> | null
): ManualDeployConfigDraft {
  const envRows: ManualEnvRowDraft[] = Object.entries(initial?.env_vars ?? {}).map(
    ([k, v], idx) => ({
      id: `env-${idx}-${k}`,
      key: k,
      value: v,
    })
  );
  return {
    runtime: initial?.runtime ?? "node20",
    branch: initial?.branch ?? "main",
    source_mode: initial?.source_mode ?? "git",
    hosting_mode: initial?.hosting_mode ?? "scale_to_zero",
    idle_sleep_minutes:
      initial?.idle_sleep_minutes != null ? String(initial.idle_sleep_minutes) : "15",
    root_directory: initial?.root_directory ?? ".",
    install_command: initial?.install_command ?? "npm ci || npm install",
    build_command: initial?.build_command ?? "npm run build",
    start_command: initial?.start_command ?? "npm run start -- -H 0.0.0.0 -p $PORT",
    output_directory: initial?.output_directory ?? "dist",
    dockerfile_path: initial?.dockerfile_path ?? "Dockerfile",
    app_port: initial?.app_port != null ? String(initial.app_port) : "3000",
    healthcheck_path: initial?.healthcheck_path ?? "/",
    env_rows: envRows,
    bulk_env_text: "",
  };
}

export function parseEnvRowsMap(rows: ManualEnvRowDraft[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    const k = row.key.trim();
    if (!k) continue;
    out[k] = row.value;
  }
  return out;
}

export function parseBulkDotEnvText(rawText: string): ManualEnvRowDraft[] {
  const parsed: ManualEnvRowDraft[] = [];
  const lines = rawText.split(/\r?\n/);
  for (let i = 0; i < lines.length; i++) {
    const trimmed = lines[i].trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const withoutExport = trimmed.startsWith("export ")
      ? trimmed.slice("export ".length).trim()
      : trimmed;
    const eqIdx = withoutExport.indexOf("=");
    if (eqIdx <= 0) continue;
    const key = withoutExport.slice(0, eqIdx).trim();
    let val = withoutExport.slice(eqIdx + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    }
    if (!key) continue;
    parsed.push({ id: `bulk-${Date.now()}-${i}-${key}`, key, value: val });
  }
  return parsed;
}

export function validateManualDeployDraft(draft: ManualDeployConfigDraft): string | null {
  if (
    draft.runtime === "node20" ||
    draft.runtime === "python312" ||
    draft.runtime === "polyglot"
  ) {
    if (!draft.start_command.trim()) {
      return `Start command is required for manual ${draft.runtime} deployments.`;
    }
  }
  if (draft.runtime === "static" && !draft.output_directory.trim()) {
    return "Output directory is required when Runtime is Static Site (use '.' for plain HTML).";
  }
  if (draft.runtime === "dockerfile" && !draft.dockerfile_path.trim()) {
    return "Dockerfile path is required when Runtime is Custom Dockerfile.";
  }
  const parsedPort = Number(draft.app_port.trim() || "3000");
  if (!Number.isInteger(parsedPort) || parsedPort < 1 || parsedPort > 65535) {
    return "App port must be an integer between 1 and 65535.";
  }
  const parsedIdle = Number(draft.idle_sleep_minutes.trim() || "15");
  if (!Number.isInteger(parsedIdle) || parsedIdle < 1 || parsedIdle > 1440) {
    return "Idle sleep minutes must be between 1 and 1440.";
  }
  return null;
}

export function manualDraftToConfig(draft: ManualDeployConfigDraft): ManualDeployConfig {
  const port = Number(draft.app_port.trim() || "3000");
  const idle = Number(draft.idle_sleep_minutes.trim() || "15");
  const hcRaw = draft.healthcheck_path.trim() || "/";
  return {
    deploy_mode: "manual",
    runtime: draft.runtime,
    root_directory: draft.root_directory.trim() || ".",
    install_command: draft.install_command.trim() || null,
    build_command: draft.build_command.trim() || null,
    start_command:
      draft.runtime === "static" || draft.runtime === "dockerfile"
        ? null
        : draft.start_command.trim() || null,
    output_directory:
      draft.runtime === "static" ? draft.output_directory.trim() || "dist" : null,
    dockerfile_path:
      draft.runtime === "dockerfile" ? draft.dockerfile_path.trim() || "Dockerfile" : "Dockerfile",
    app_port: Number.isInteger(port) && port >= 1 && port <= 65535 ? port : 3000,
    healthcheck_path: hcRaw.startsWith("/") ? hcRaw : `/${hcRaw}`,
    env_vars: parseEnvRowsMap(draft.env_rows),
    branch: draft.branch.trim() || "main",
    source_mode: draft.source_mode,
    hosting_mode: draft.hosting_mode,
    idle_sleep_minutes: Number.isInteger(idle) && idle >= 1 && idle <= 1440 ? idle : 15,
    auto_deploy_on_push: false,
  };
}

export function manualDraftToSessionOverrides(
  draft: ManualDeployConfigDraft,
  existing?: SessionOverrides | null
): SessionOverrides {
  const cfg = manualDraftToConfig(draft);
  return {
    ...(existing ?? {}),
    deploy_mode: "manual",
    runtime: cfg.runtime,
    root_subdir: cfg.root_directory === "." ? null : cfg.root_directory,
    install_cmd: cfg.install_command,
    build_cmd: cfg.build_command,
    start_cmd: cfg.start_command,
    output_dir: cfg.output_directory,
    dockerfile_path: cfg.runtime === "dockerfile" ? cfg.dockerfile_path : null,
    port: cfg.app_port,
    healthcheck_path: cfg.healthcheck_path,
    source_mode: cfg.source_mode,
    env_overrides: {
      ...(existing?.env_overrides ?? {}),
      ...cfg.env_vars,
    },
  };
}

export function generateManualDockerfilePreview(draft: ManualDeployConfigDraft): string {
  const cfg = manualDraftToConfig(draft);
  const copySrc = cfg.root_directory === "." ? "." : `${cfg.root_directory}/`;

  if (cfg.runtime === "dockerfile") {
    const dfRel =
      cfg.root_directory === "."
        ? cfg.dockerfile_path || "Dockerfile"
        : `${cfg.root_directory}/${cfg.dockerfile_path || "Dockerfile"}`;
    return [
      `# Direct BuildKit build (no auto-detection)`,
      `buildctl build --local dockerfile=${dfRel} --opt build-arg:PORT=${cfg.app_port}`,
      `# Route traffic -> container:${cfg.app_port} (probe ${cfg.healthcheck_path})`,
    ].join("\n");
  }

  if (cfg.runtime === "static") {
    const outDir = cfg.output_directory || "dist";
    const assetSrc =
      cfg.root_directory === "."
        ? outDir
        : outDir === "."
          ? cfg.root_directory
          : `${cfg.root_directory}/${outDir}`;
    if (!cfg.install_command && !cfg.build_command) {
      return [
        `# Direct Static Host Copy (0 MB container overhead)`,
        `cp -a "${assetSrc}/." /var/lib/branchbox/static/<deployment_id>/`,
        `chmod 0775 /var/lib/branchbox/static/<deployment_id> (0664 files)`,
      ].join("\n");
    }
    return [
      `FROM registry:5000/branchbox/branchbox-base-node20:latest AS bb-builder`,
      `WORKDIR /app`,
      `COPY ${copySrc} /app/`,
      cfg.install_command ? `RUN ${cfg.install_command}` : null,
      cfg.build_command ? `RUN ${cfg.build_command}` : null,
      `# Export ${assetSrc}/ -> /var/lib/branchbox/static/<deployment_id>/`,
    ]
      .filter(Boolean)
      .join("\n");
  }

  const baseImg =
    cfg.runtime === "python312"
      ? "registry:5000/branchbox/branchbox-base-python-ml:latest"
      : cfg.runtime === "polyglot"
        ? "registry:5000/branchbox/branchbox-base-polyglot:latest"
        : "registry:5000/branchbox/branchbox-base-node20:latest";

  return [
    `FROM ${baseImg}`,
    `WORKDIR /app`,
    `COPY ${copySrc} /app/`,
    cfg.install_command ? `RUN ${cfg.install_command}` : null,
    cfg.build_command ? `RUN ${cfg.build_command}` : null,
    `ENV PORT=${cfg.app_port} HOST=0.0.0.0 HOSTNAME=0.0.0.0 HOME=/tmp MPLCONFIGDIR=/tmp/matplotlib XDG_CACHE_HOME=/tmp/.cache`,
    `EXPOSE ${cfg.app_port}`,
    `CMD ${JSON.stringify(["/bin/sh", "-c", cfg.start_command || "<start_command required>"])}`,
  ]
    .filter(Boolean)
    .join("\n");
}
