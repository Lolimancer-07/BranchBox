"use client";

import {
  BackingServiceKind,
  DeployMode,
  ManualRuntime,
  MonorepoAppCandidate,
  PreviewMode,
  ResourceProfile,
  SessionOverrides,
} from "./types";
import { MANUAL_RUNTIME_OPTIONS } from "./ManualDeployPresets";

const BACKING_KINDS: { kind: BackingServiceKind; label: string }[] = [
  { kind: "postgres", label: "Postgres" },
  { kind: "redis", label: "Redis" },
  { kind: "mysql", label: "MySQL" },
  { kind: "mongo", label: "MongoDB" },
];

const RESOURCE_PROFILES: { value: ResourceProfile; label: string }[] = [
  { value: "small", label: "Small (256MB / 0.5vCPU)" },
  { value: "standard", label: "Standard (512MB / 1vCPU)" },
  { value: "large", label: "Large (1GB / 1vCPU)" },
  { value: "ml", label: "ML (3GB / 2vCPU)" },
  { value: "polyglot_ml", label: "Polyglot ML (3GB / 2vCPU)" },
];

export interface OverridesDraft {
  deploy_mode: "" | DeployMode;
  runtime: "" | ManualRuntime;
  healthcheck_path: string;
  root_subdir: string;
  selected_apps: string[];
  dockerfile_path: string;
  install_cmd: string;
  start_cmd: string;
  build_cmd: string;
  migrate_cmd: string;
  seed_cmd: string;
  setup_cmd: string;
  port: string;
  resource_profile: "" | ResourceProfile;
  preview_mode: "" | PreviewMode;
  startup_timeout_seconds: string;
  loopback_forwarder: boolean;
  backing_services: BackingServiceKind[];
  apt_pkgs: string;
  env_overrides_text: string;
  allow_submodules: boolean;
  allow_lfs: boolean;
}

export function createEmptyOverridesDraft(initial?: Partial<SessionOverrides> | null): OverridesDraft {
  const backingKinds: BackingServiceKind[] = [];
  for (const item of initial?.backing_services ?? []) {
    const kind = typeof item === "string" ? item : item.kind;
    if (!backingKinds.includes(kind)) {
      backingKinds.push(kind);
    }
  }
  const envLines = initial?.env_overrides
    ? Object.entries(initial.env_overrides).map(([k, v]) => `${k}=${v}`)
    : [];

  return {
    deploy_mode: initial?.deploy_mode ?? "",
    runtime: initial?.runtime ?? "",
    healthcheck_path: initial?.healthcheck_path ?? "",
    root_subdir: initial?.root_subdir ?? "",
    selected_apps: initial?.selected_apps ? [...initial.selected_apps] : [],
    dockerfile_path: initial?.dockerfile_path ?? "",
    install_cmd: initial?.install_cmd ?? "",
    start_cmd: initial?.start_cmd ?? "",
    build_cmd: initial?.build_cmd ?? "",
    migrate_cmd: initial?.migrate_cmd ?? "",
    seed_cmd: initial?.seed_cmd ?? "",
    setup_cmd: initial?.setup_cmd ?? "",
    port: initial?.port != null ? String(initial.port) : "",
    resource_profile: initial?.resource_profile ?? "",
    preview_mode: initial?.preview_mode ?? "",
    startup_timeout_seconds:
      initial?.startup_timeout_seconds != null ? String(initial.startup_timeout_seconds) : "",
    loopback_forwarder: initial?.loopback_forwarder ?? true,
    backing_services: backingKinds,
    apt_pkgs: (initial?.apt_pkgs ?? []).join(", "),
    env_overrides_text: envLines.join("\n"),
    allow_submodules: initial?.allow_submodules ?? false,
    allow_lfs: initial?.allow_lfs ?? false,
  };
}

export function serializeOverridesDraft(draft: OverridesDraft): {
  overrides: SessionOverrides | null;
  error: string | null;
} {
  const out: SessionOverrides = {};

  if (draft.deploy_mode) out.deploy_mode = draft.deploy_mode;
  if (draft.runtime) out.runtime = draft.runtime;
  if (draft.healthcheck_path.trim()) out.healthcheck_path = draft.healthcheck_path.trim();
  if (draft.root_subdir.trim()) out.root_subdir = draft.root_subdir.trim();
  if (draft.selected_apps.length > 0) out.selected_apps = draft.selected_apps;
  if (draft.dockerfile_path.trim()) out.dockerfile_path = draft.dockerfile_path.trim();
  if (draft.install_cmd.trim()) out.install_cmd = draft.install_cmd.trim();
  if (draft.start_cmd.trim()) out.start_cmd = draft.start_cmd.trim();
  if (draft.build_cmd.trim()) out.build_cmd = draft.build_cmd.trim();
  if (draft.migrate_cmd.trim()) out.migrate_cmd = draft.migrate_cmd.trim();
  if (draft.seed_cmd.trim()) out.seed_cmd = draft.seed_cmd.trim();
  if (draft.setup_cmd.trim()) out.setup_cmd = draft.setup_cmd.trim();

  if (draft.port.trim()) {
    const parsedPort = Number(draft.port.trim());
    if (!Number.isInteger(parsedPort) || parsedPort < 1 || parsedPort > 65535) {
      return { overrides: null, error: "Override port must be an integer between 1 and 65535." };
    }
    out.port = parsedPort;
  }

  if (draft.resource_profile) {
    out.resource_profile = draft.resource_profile;
  }
  if (draft.preview_mode) {
    out.preview_mode = draft.preview_mode;
  }

  if (draft.startup_timeout_seconds.trim()) {
    const timeoutSec = Number(draft.startup_timeout_seconds.trim());
    if (!Number.isInteger(timeoutSec) || timeoutSec < 10 || timeoutSec > 600) {
      return { overrides: null, error: "Startup timeout must be between 10 and 600 seconds." };
    }
    out.startup_timeout_seconds = timeoutSec;
  }

  if (!draft.loopback_forwarder) {
    out.loopback_forwarder = false;
  }

  if (draft.backing_services.length > 0) {
    out.backing_services = [...draft.backing_services];
  }

  const pkgs = draft.apt_pkgs
    .split(/[,\s]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (pkgs.length > 0) {
    out.apt_pkgs = Array.from(new Set(pkgs));
  }

  if (draft.env_overrides_text.trim()) {
    const envMap: Record<string, string> = {};
    for (const rawLine of draft.env_overrides_text.split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith("#")) continue;
      const eqIdx = line.indexOf("=");
      if (eqIdx <= 0) {
        return {
          overrides: null,
          error: `Invalid env override line '${line}'. Use KEY=VALUE format.`,
        };
      }
      const key = line.slice(0, eqIdx).trim();
      const value = line.slice(eqIdx + 1);
      if (!/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(key)) {
        return {
          overrides: null,
          error: `Invalid env override key '${key}'.`,
        };
      }
      envMap[key] = value;
    }
    if (Object.keys(envMap).length > 0) {
      out.env_overrides = envMap;
    }
  }

  if (draft.allow_submodules) out.allow_submodules = true;
  if (draft.allow_lfs) out.allow_lfs = true;

  return {
    overrides: Object.keys(out).length > 0 ? out : null,
    error: null,
  };
}

interface OverridesEditorProps {
  draft: OverridesDraft;
  onChange: (next: OverridesDraft) => void;
  monorepoApps?: MonorepoAppCandidate[];
  compact?: boolean;
}

export function OverridesEditor({
  draft,
  onChange,
  monorepoApps = [],
  compact = false,
}: OverridesEditorProps) {
  const toggleBacking = (kind: BackingServiceKind) => {
    const exists = draft.backing_services.includes(kind);
    const next = exists
      ? draft.backing_services.filter((k) => k !== kind)
      : [...draft.backing_services, kind];
    onChange({ ...draft, backing_services: next });
  };

  const toggleApp = (appPath: string) => {
    const exists = draft.selected_apps.includes(appPath);
    const next = exists
      ? draft.selected_apps.filter((p) => p !== appPath)
      : [...draft.selected_apps, appPath];
    onChange({ ...draft, selected_apps: next });
  };

  return (
    <div className="space-y-3 rounded-md border border-[#E4E4E7] bg-[#FFFFFF] p-3 text-xs">
      {monorepoApps.length > 0 && (
        <div className="rounded border border-[#0891B2]/30 bg-[#0891B2]/5 p-2.5">
          <div className="mb-1.5 flex items-center justify-between">
            <span className="text-[11px] font-semibold text-[#18181B]">
              Monorepo Apps Detected ({monorepoApps.length})
            </span>
            <span className="font-mono text-[10px] text-[#52525B]">
              Select up to 8 services or pick a root subdir
            </span>
          </div>
          <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
            {monorepoApps.map((app) => {
              const checked = draft.selected_apps.includes(app.path);
              return (
                <div
                  key={app.path}
                  className="flex items-center justify-between gap-2 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-1.5"
                >
                  <label className="flex min-w-0 cursor-pointer items-center gap-2">
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggleApp(app.path)}
                      className="h-3.5 w-3.5 rounded border-[#D4D4D8] text-[#0891B2]"
                    />
                    <div className="min-w-0">
                      <div className="truncate font-mono text-[11px] font-medium text-[#18181B]">
                        {app.name}
                      </div>
                      <div className="truncate font-mono text-[10px] text-[#52525B]">
                        {app.path} · {app.language}
                        {app.port ? ` :${app.port}` : ""}
                      </div>
                    </div>
                  </label>
                  <button
                    type="button"
                    onClick={() =>
                      onChange({
                        ...draft,
                        root_subdir: app.path,
                        port: app.port && !draft.port ? String(app.port) : draft.port,
                      })
                    }
                    className="shrink-0 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B] hover:border-[#0891B2] hover:text-[#0891B2]"
                  >
                    Use root
                  </button>
                </div>
              );
            })}
          </div>
        </div>
      )}

      <div className={`grid grid-cols-1 gap-2.5 ${compact ? "sm:grid-cols-2" : "sm:grid-cols-3"}`}>
        <div>
          <label
            htmlFor="bb-override-deploy-mode"
            className="mb-1 block text-[10.5px] font-medium text-[#52525B]"
          >
            Deploy Mode
          </label>
          <select
            id="bb-override-deploy-mode"
            aria-label="Override deploy mode"
            value={draft.deploy_mode}
            onChange={(e) =>
              onChange({ ...draft, deploy_mode: e.target.value as "" | DeployMode })
            }
            className="h-8 w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-[11px] text-[#18181B]"
          >
            <option value="manual">Manual (Deterministic)</option>
          </select>
        </div>

        <div>
          <label
            htmlFor="bb-override-runtime"
            className="mb-1 block text-[10.5px] font-medium text-[#52525B]"
          >
            Manual Runtime
          </label>
          <select
            id="bb-override-runtime"
            aria-label="Override manual runtime"
            value={draft.runtime}
            onChange={(e) =>
              onChange({ ...draft, runtime: e.target.value as "" | ManualRuntime })
            }
            className="h-8 w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-[11px] text-[#18181B]"
          >
            <option value="">Explicit override...</option>
            {MANUAL_RUNTIME_OPTIONS.map((rt) => (
              <option key={rt.value} value={rt.value}>
                {rt.value}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Install Command
          </label>
          <input
            type="text"
            value={draft.install_cmd}
            onChange={(e) => onChange({ ...draft, install_cmd: e.target.value })}
            placeholder="e.g. npm install"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Root Subdir
          </label>
          <input
            type="text"
            value={draft.root_subdir}
            onChange={(e) => onChange({ ...draft, root_subdir: e.target.value })}
            placeholder="e.g. apps/web"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Dockerfile Path
          </label>
          <input
            type="text"
            value={draft.dockerfile_path}
            onChange={(e) => onChange({ ...draft, dockerfile_path: e.target.value })}
            placeholder="e.g. Dockerfile.prod"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Primary Port
          </label>
          <input
            type="number"
            min={1}
            max={65535}
            value={draft.port}
            onChange={(e) => onChange({ ...draft, port: e.target.value })}
            placeholder="auto"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Healthcheck Path
          </label>
          <input
            type="text"
            value={draft.healthcheck_path}
            onChange={(e) => onChange({ ...draft, healthcheck_path: e.target.value })}
            placeholder="/"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div className={compact ? "sm:col-span-2" : "sm:col-span-2"}>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Start Command
          </label>
          <input
            type="text"
            value={draft.start_cmd}
            onChange={(e) => onChange({ ...draft, start_cmd: e.target.value })}
            placeholder="e.g. uvicorn main:app --host 0.0.0.0 --port $PORT"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Resource Profile
          </label>
          <select
            value={draft.resource_profile}
            onChange={(e) =>
              onChange({ ...draft, resource_profile: e.target.value as "" | ResourceProfile })
            }
            className="h-8 w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-[11px] text-[#18181B]"
          >
            <option value="">Default profile</option>
            {RESOURCE_PROFILES.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label
            htmlFor="bb-override-preview-mode"
            className="mb-1 block text-[10.5px] font-medium text-[#52525B]"
          >
            JS/TS Preview Mode
          </label>
          <select
            id="bb-override-preview-mode"
            aria-label="JS/TS Preview Mode"
            value={draft.preview_mode}
            onChange={(e) =>
              onChange({ ...draft, preview_mode: e.target.value as "" | PreviewMode })
            }
            className="h-8 w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-[11px] text-[#18181B]"
          >
            <option value="">Default preview mode</option>
            <option value="fast">Fast Preview (Dev Server)</option>
            <option value="production">Production Build</option>
          </select>
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Build Command
          </label>
          <input
            type="text"
            value={draft.build_cmd}
            onChange={(e) => onChange({ ...draft, build_cmd: e.target.value })}
            placeholder="e.g. npm run build"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Migrate Command
          </label>
          <input
            type="text"
            value={draft.migrate_cmd}
            onChange={(e) => onChange({ ...draft, migrate_cmd: e.target.value })}
            placeholder="e.g. npx prisma migrate deploy"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Seed Command
          </label>
          <input
            type="text"
            value={draft.seed_cmd}
            onChange={(e) => onChange({ ...draft, seed_cmd: e.target.value })}
            placeholder="e.g. python seed.py"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Apt Packages (allowlist)
          </label>
          <input
            type="text"
            value={draft.apt_pkgs}
            onChange={(e) => onChange({ ...draft, apt_pkgs: e.target.value })}
            placeholder="ffmpeg, libsndfile1"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Startup Timeout (10-600s)
          </label>
          <input
            type="number"
            min={10}
            max={600}
            value={draft.startup_timeout_seconds}
            onChange={(e) => onChange({ ...draft, startup_timeout_seconds: e.target.value })}
            placeholder="auto"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>

        <div>
          <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
            Setup Command
          </label>
          <input
            type="text"
            value={draft.setup_cmd}
            onChange={(e) => onChange({ ...draft, setup_cmd: e.target.value })}
            placeholder="optional pre-start command"
            className="h-8 w-full rounded border border-[#E4E4E7] px-2 font-mono text-[11px] text-[#18181B]"
          />
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[#E4E4E7] pt-2.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-mono text-[10px] font-medium uppercase text-[#52525B]">
            Backing:
          </span>
          {BACKING_KINDS.map((b) => {
            const active = draft.backing_services.includes(b.kind);
            return (
              <button
                key={b.kind}
                type="button"
                onClick={() => toggleBacking(b.kind)}
                className={`rounded border px-2 py-0.5 font-mono text-[10.5px] transition-colors ${
                  active
                    ? "border-[#0891B2] bg-[#0891B2] text-[#FFFFFF]"
                    : "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B] hover:border-[#0891B2]/50"
                }`}
              >
                {b.label}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-3 text-[11px] text-[#52525B]">
          <label className="inline-flex cursor-pointer items-center gap-1">
            <input
              type="checkbox"
              checked={draft.loopback_forwarder}
              onChange={(e) => onChange({ ...draft, loopback_forwarder: e.target.checked })}
              className="h-3.5 w-3.5 rounded border-[#D4D4D8] text-[#0891B2]"
            />
            <span>Loopback relay</span>
          </label>
          <label className="inline-flex cursor-pointer items-center gap-1">
            <input
              type="checkbox"
              checked={draft.allow_submodules}
              onChange={(e) => onChange({ ...draft, allow_submodules: e.target.checked })}
              className="h-3.5 w-3.5 rounded border-[#D4D4D8] text-[#0891B2]"
            />
            <span>Submodules</span>
          </label>
          <label className="inline-flex cursor-pointer items-center gap-1">
            <input
              type="checkbox"
              checked={draft.allow_lfs}
              onChange={(e) => onChange({ ...draft, allow_lfs: e.target.checked })}
              className="h-3.5 w-3.5 rounded border-[#D4D4D8] text-[#0891B2]"
            />
            <span>Git LFS</span>
          </label>
        </div>
      </div>

      <div>
        <label className="mb-1 block text-[10.5px] font-medium text-[#52525B]">
          Env Overrides (KEY=VALUE per line, never logged)
        </label>
        <textarea
          rows={2}
          value={draft.env_overrides_text}
          onChange={(e) => onChange({ ...draft, env_overrides_text: e.target.value })}
          placeholder="NODE_ENV=development&#10;NEXT_PUBLIC_APP_ENV=preview"
          className="w-full rounded border border-[#E4E4E7] p-2 font-mono text-[11px] text-[#18181B]"
        />
      </div>
    </div>
  );
}

