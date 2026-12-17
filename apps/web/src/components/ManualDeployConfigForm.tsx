"use client";

import { useMemo, useState } from "react";
import { AlertCircle, CheckCircle2, Code2, FileText, KeyRound, Plus, Trash2 } from "lucide-react";

import {
  MANUAL_DEPLOY_PRESETS,
  MANUAL_RUNTIME_OPTIONS,
  generateManualDockerfilePreview,
  parseBulkDotEnvText,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
  type ManualDeployPreset,
} from "./ManualDeployPresets";
import type { ManualRuntime } from "./types";

interface ManualDeployConfigFormProps {
  value: ManualDeployConfigDraft;
  onChange: (next: ManualDeployConfigDraft) => void;
  showBranch?: boolean;
  availableBranches?: string[];
  showSourceMode?: boolean;
  showEnvVars?: boolean;
  compact?: boolean;
  validationError?: string | null;
  title?: string;
}

export default function ManualDeployConfigForm({
  value,
  onChange,
  showBranch = true,
  availableBranches = [],
  showSourceMode = false,
  showEnvVars = true,
  compact = false,
  validationError,
  title = "Manual Build & Runtime Configuration",
}: ManualDeployConfigFormProps) {
  const [showBulkPaste, setShowBulkPaste] = useState(false);
  const [showPreview, setShowPreview] = useState(!compact);

  const computedValidationError = useMemo(
    () => validationError ?? validateManualDeployDraft(value),
    [validationError, value]
  );

  const previewText = useMemo(() => generateManualDockerfilePreview(value), [value]);

  const activePresetId = useMemo(() => {
    const match = MANUAL_DEPLOY_PRESETS.find(
      (p) =>
        p.runtime === value.runtime &&
        p.install_command === value.install_command &&
        p.build_command === value.build_command &&
        (p.runtime === "static"
          ? p.output_directory === value.output_directory
          : p.runtime === "dockerfile"
            ? p.dockerfile_path === value.dockerfile_path
            : p.start_command === value.start_command)
    );
    return match?.id ?? null;
  }, [value]);

  const applyPreset = (preset: ManualDeployPreset) => {
    onChange({
      ...value,
      runtime: preset.runtime,
      install_command: preset.install_command,
      build_command: preset.build_command,
      start_command: preset.start_command,
      output_directory: preset.output_directory || value.output_directory || "dist",
      dockerfile_path: preset.dockerfile_path || "Dockerfile",
      app_port: String(preset.app_port),
      healthcheck_path: preset.healthcheck_path || "/",
    });
  };

  const applyBulkEnv = () => {
    const parsed = parseBulkDotEnvText(value.bulk_env_text || "");
    if (parsed.length === 0) return;
    const existingKeys = new Set(value.env_rows.map((r) => r.key.trim()).filter(Boolean));
    const merged = [...value.env_rows.filter((r) => r.key.trim())];
    for (const item of parsed) {
      if (existingKeys.has(item.key)) {
        const idx = merged.findIndex((r) => r.key.trim() === item.key);
        if (idx >= 0) merged[idx] = { ...merged[idx], value: item.value };
      } else {
        merged.push(item);
      }
    }
    onChange({ ...value, env_rows: merged, bulk_env_text: "" });
    setShowBulkPaste(false);
  };

  const isServerRuntime =
    value.runtime === "node20" || value.runtime === "python312" || value.runtime === "polyglot";

  return (
    <div
      data-testid="manual-deploy-config-form"
      className={`rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] ${
        compact ? "p-3.5 space-y-3" : "p-5 space-y-4"
      }`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E5E7EB] pb-2.5">
        <div>
          <h3 className="text-xs font-semibold text-[#0A0A0A]">{title}</h3>
          <p className="mt-0.5 text-[11px] text-[#64748B]">
            100% deterministic build — runs only the exact commands you specify below.
          </p>
        </div>
        <span className="inline-flex items-center gap-1 rounded border border-[#A5F3FC] bg-[#ECFEFF] px-2 py-0.5 font-mono text-[10px] font-medium text-[#0891B2]">
          <CheckCircle2 className="h-3 w-3" />
          <span>manual</span>
        </span>
      </div>

      {/* 8 Editable Quick-Fill Presets */}
      <div>
        <span className="block text-[11px] font-medium text-[#64748B]">
          Quick-Fill Presets (editable before deploy)
        </span>
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {MANUAL_DEPLOY_PRESETS.map((preset) => {
            const active = activePresetId === preset.id;
            return (
              <button
                key={preset.id}
                type="button"
                aria-pressed={active}
                onClick={() => applyPreset(preset)}
                className={`rounded-md border px-2.5 py-1 text-[11px] font-medium transition-colors ${
                  active
                    ? "border-[#06B6D4] bg-[#ECFEFF] text-[#0891B2]"
                    : "border-[#E5E7EB] bg-[#F7F8FA] text-[#0A0A0A] hover:border-[#CBD5E1] hover:bg-white"
                }`}
              >
                {preset.label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Runtime, Branch, Source Mode & Root Directory */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label
            htmlFor="manual-runtime"
            className="block text-[11px] font-medium text-[#64748B]"
          >
            Runtime
          </label>
          <select
            id="manual-runtime"
            aria-label="Manual runtime"
            value={value.runtime}
            onChange={(e) => {
              const nextRt = e.target.value as ManualRuntime;
              onChange({
                ...value,
                runtime: nextRt,
                output_directory:
                  nextRt === "static" && !value.output_directory.trim()
                    ? "dist"
                    : value.output_directory,
              });
            }}
            className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
          >
            {MANUAL_RUNTIME_OPTIONS.map((rt) => (
              <option key={rt.value} value={rt.value}>
                {rt.label}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label
            htmlFor="manual-root-directory"
            className="block text-[11px] font-medium text-[#64748B]"
          >
            Root Directory
          </label>
          <input
            id="manual-root-directory"
            aria-label="Root directory"
            type="text"
            value={value.root_directory}
            onChange={(e) => onChange({ ...value, root_directory: e.target.value })}
            placeholder="."
            className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
          />
        </div>

        {showBranch && (
          <div>
            <label
              htmlFor="manual-branch"
              className="block text-[11px] font-medium text-[#64748B]"
            >
              Branch / Ref
            </label>
            {availableBranches.length > 0 ? (
              <select
                id="manual-branch"
                aria-label="Branch or ref"
                value={value.branch}
                onChange={(e) => onChange({ ...value, branch: e.target.value })}
                className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
              >
                {availableBranches.map((br) => (
                  <option key={br} value={br}>
                    {br}
                  </option>
                ))}
              </select>
            ) : (
              <input
                id="manual-branch"
                aria-label="Branch or ref"
                type="text"
                value={value.branch}
                onChange={(e) => onChange({ ...value, branch: e.target.value })}
                placeholder="main"
                className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
              />
            )}
          </div>
        )}

        {showSourceMode && (
          <div>
            <span className="block text-[11px] font-medium text-[#64748B]">
              Source Code Mode
            </span>
            <div
              role="group"
              aria-label="Source code mode"
              className="mt-1 grid h-8 grid-cols-2 rounded-md border border-[#E5E7EB] bg-[#F7F8FA] p-0.5"
            >
              <button
                type="button"
                aria-pressed={value.source_mode === "git"}
                onClick={() => onChange({ ...value, source_mode: "git" })}
                className={`rounded text-[11px] font-medium transition-colors ${
                  value.source_mode === "git"
                    ? "border border-[#A5F3FC] bg-[#ECFEFF] text-[#0891B2]"
                    : "text-[#64748B] hover:text-[#0A0A0A]"
                }`}
              >
                Git Ref
              </button>
              <button
                type="button"
                aria-pressed={value.source_mode === "workspace"}
                onClick={() => onChange({ ...value, source_mode: "workspace" })}
                className={`rounded text-[11px] font-medium transition-colors ${
                  value.source_mode === "workspace"
                    ? "border border-[#A5F3FC] bg-[#ECFEFF] text-[#0891B2]"
                    : "text-[#64748B] hover:text-[#0A0A0A]"
                }`}
              >
                Live /workspace
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Build & Run Commands */}
      {value.runtime !== "dockerfile" && (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label
              htmlFor="manual-install-cmd"
              className="block text-[11px] font-medium text-[#64748B]"
            >
              Install Command (optional)
            </label>
            <input
              id="manual-install-cmd"
              aria-label="Install command"
              type="text"
              value={value.install_command}
              onChange={(e) => onChange({ ...value, install_command: e.target.value })}
              placeholder={
                value.runtime === "python312"
                  ? "pip install --no-cache-dir -r requirements.txt"
                  : "npm ci || npm install"
              }
              className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
            />
          </div>

          <div>
            <label
              htmlFor="manual-build-cmd"
              className="block text-[11px] font-medium text-[#64748B]"
            >
              Build Command (optional)
            </label>
            <input
              id="manual-build-cmd"
              aria-label="Build command"
              type="text"
              value={value.build_command}
              onChange={(e) => onChange({ ...value, build_command: e.target.value })}
              placeholder={value.runtime === "node20" || value.runtime === "static" ? "npm run build" : ""}
              className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
            />
          </div>
        </div>
      )}

      {/* Runtime-Specific Entry Field + Port + Healthcheck Path */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-12">
        {isServerRuntime && (
          <div className="sm:col-span-6">
            <label
              htmlFor="manual-start-cmd"
              className="block text-[11px] font-medium text-[#64748B]"
            >
              Start Command <span className="text-[#DC2626]">*</span>
            </label>
            <input
              id="manual-start-cmd"
              aria-label="Start command"
              type="text"
              value={value.start_command}
              onChange={(e) => onChange({ ...value, start_command: e.target.value })}
              placeholder={
                value.runtime === "python312"
                  ? "uvicorn main:app --host 0.0.0.0 --port $PORT"
                  : "npm run start -- -H 0.0.0.0 -p $PORT"
              }
              className={`mt-1 h-8 w-full rounded-md border bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:outline-none ${
                !value.start_command.trim()
                  ? "border-[#FCA5A5] focus:border-[#DC2626]"
                  : "border-[#E5E7EB] focus:border-[#06B6D4]"
              }`}
            />
          </div>
        )}

        {value.runtime === "static" && (
          <div className="sm:col-span-6">
            <label
              htmlFor="manual-output-dir"
              className="block text-[11px] font-medium text-[#64748B]"
            >
              Output Directory <span className="text-[#DC2626]">*</span>
            </label>
            <input
              id="manual-output-dir"
              aria-label="Output directory"
              type="text"
              value={value.output_directory}
              onChange={(e) => onChange({ ...value, output_directory: e.target.value })}
              placeholder="dist (or . for plain HTML)"
              className={`mt-1 h-8 w-full rounded-md border bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:outline-none ${
                !value.output_directory.trim()
                  ? "border-[#FCA5A5] focus:border-[#DC2626]"
                  : "border-[#E5E7EB] focus:border-[#06B6D4]"
              }`}
            />
          </div>
        )}

        {value.runtime === "dockerfile" && (
          <div className="sm:col-span-6">
            <label
              htmlFor="manual-dockerfile-path"
              className="block text-[11px] font-medium text-[#64748B]"
            >
              Dockerfile Path <span className="text-[#DC2626]">*</span>
            </label>
            <input
              id="manual-dockerfile-path"
              aria-label="Dockerfile path"
              type="text"
              value={value.dockerfile_path}
              onChange={(e) => onChange({ ...value, dockerfile_path: e.target.value })}
              placeholder="Dockerfile"
              className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
            />
          </div>
        )}

        <div className="sm:col-span-3">
          <label
            htmlFor="manual-app-port"
            className="block text-[11px] font-medium text-[#64748B]"
          >
            App Port
          </label>
          <input
            id="manual-app-port"
            aria-label="App port"
            type="number"
            min={1}
            max={65535}
            value={value.app_port}
            onChange={(e) => onChange({ ...value, app_port: e.target.value })}
            className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
          />
        </div>

        <div className="sm:col-span-3">
          <label
            htmlFor="manual-healthcheck-path"
            className="block text-[11px] font-medium text-[#64748B]"
          >
            Healthcheck Path
          </label>
          <input
            id="manual-healthcheck-path"
            aria-label="Healthcheck path"
            type="text"
            value={value.healthcheck_path}
            onChange={(e) => onChange({ ...value, healthcheck_path: e.target.value })}
            placeholder="/"
            className="mt-1 h-8 w-full rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
          />
        </div>
      </div>

      {/* Env Vars + Bulk .env Paste */}
      {showEnvVars && (
        <div className="border-t border-[#E5E7EB] pt-3 space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-[#0A0A0A]">
              <KeyRound className="h-3.5 w-3.5 text-[#0891B2]" />
              <span>Environment Variables</span>
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setShowBulkPaste((v) => !v)}
                className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#F7F8FA] px-2 py-0.5 text-[11px] font-medium text-[#0A0A0A] hover:bg-white"
              >
                <FileText className="h-3 w-3 text-[#64748B]" />
                <span>{showBulkPaste ? "Hide .env Paste" : "Paste .env"}</span>
              </button>
              <button
                type="button"
                onClick={() =>
                  onChange({
                    ...value,
                    env_rows: [
                      ...value.env_rows,
                      { id: `row-${Date.now()}-${value.env_rows.length}`, key: "", value: "" },
                    ],
                  })
                }
                className="inline-flex items-center gap-1 rounded border border-[#E5E7EB] bg-white px-2 py-0.5 text-[11px] font-medium text-[#0A0A0A] hover:bg-[#F7F8FA]"
              >
                <Plus className="h-3 w-3" />
                <span>Add Variable</span>
              </button>
            </div>
          </div>

          {showBulkPaste && (
            <div className="rounded-md border border-[#E5E7EB] bg-[#F7F8FA] p-2.5 space-y-2">
              <textarea
                rows={4}
                aria-label="Bulk paste .env contents"
                value={value.bulk_env_text || ""}
                onChange={(e) => onChange({ ...value, bulk_env_text: e.target.value })}
                placeholder={"DATABASE_URL=postgres://...\nNEXT_PUBLIC_API_URL=https://..."}
                className="w-full rounded border border-[#E5E7EB] bg-white p-2 font-mono text-[11px] text-[#0A0A0A] focus:border-[#06B6D4] focus:outline-none"
              />
              <div className="flex justify-end">
                <button
                  type="button"
                  onClick={applyBulkEnv}
                  className="rounded bg-[#0A0A0A] px-2.5 py-1 text-[11px] font-medium text-white hover:bg-[#27272A]"
                >
                  Apply .env Entries
                </button>
              </div>
            </div>
          )}

          {value.env_rows.length > 0 && (
            <div className="space-y-1.5">
              {value.env_rows.map((row, idx) => (
                <div key={row.id} className="grid grid-cols-12 gap-1.5">
                  <input
                    type="text"
                    aria-label={`Env key ${idx + 1}`}
                    value={row.key}
                    onChange={(e) => {
                      const nextRows = [...value.env_rows];
                      nextRows[idx] = { ...row, key: e.target.value };
                      onChange({ ...value, env_rows: nextRows });
                    }}
                    placeholder="KEY"
                    className="col-span-5 h-7 rounded border border-[#E5E7EB] bg-white px-2 font-mono text-[11px] text-[#0A0A0A]"
                  />
                  <input
                    type="password"
                    aria-label={`Env value ${idx + 1}`}
                    value={row.value}
                    onChange={(e) => {
                      const nextRows = [...value.env_rows];
                      nextRows[idx] = { ...row, value: e.target.value };
                      onChange({ ...value, env_rows: nextRows });
                    }}
                    placeholder="value"
                    className="col-span-6 h-7 rounded border border-[#E5E7EB] bg-white px-2 font-mono text-[11px] text-[#0A0A0A]"
                  />
                  <button
                    type="button"
                    aria-label={`Remove env ${idx + 1}`}
                    onClick={() => {
                      onChange({
                        ...value,
                        env_rows: value.env_rows.filter((_, i) => i !== idx),
                      });
                    }}
                    className="col-span-1 flex h-7 items-center justify-center rounded border border-[#E5E7EB] text-[#64748B] hover:border-[#FECACA] hover:text-[#DC2626]"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Read-only Exact Command / Dockerfile Execution Preview */}
      <div className="border-t border-[#E5E7EB] pt-2.5">
        <button
          type="button"
          onClick={() => setShowPreview((v) => !v)}
          className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[#64748B] hover:text-[#0A0A0A]"
        >
          <Code2 className="h-3.5 w-3.5 text-[#0891B2]" />
          <span>{showPreview ? "Hide Execution Preview" : "Show Execution Preview"}</span>
        </button>
        {showPreview && (
          <pre
            data-testid="manual-execution-preview"
            className="mt-2 overflow-x-auto rounded-md border border-[#E5E7EB] bg-[#F7F8FA] p-2.5 font-mono text-[11px] leading-5 text-[#0A0A0A]"
          >
            {previewText}
          </pre>
        )}
      </div>

      {computedValidationError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-md border border-[#FECACA] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]"
        >
          <AlertCircle className="h-3.5 w-3.5 shrink-0" />
          <span>{computedValidationError}</span>
        </div>
      )}
    </div>
  );
}
