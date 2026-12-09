"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Eye,
  EyeOff,
  KeyRound,
  Lock,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";

import type { ProjectSecretItem } from "./types";
import {
  deleteProjectSecret,
  listProjectSecrets,
  upsertProjectSecrets,
} from "../lib/projects-client";

interface ProjectSecretsModalProps {
  projectId: string;
  projectName: string;
  workspaceStatus?: string;
  isOpen: boolean;
  onClose: () => void;
  onSecretsChanged?: (count: number) => void;
  onRestartRequired?: () => Promise<void> | void;
}

export function parseEnvBlock(raw: string): Record<string, string> {
  const parsed: Record<string, string> = {};
  for (const rawLine of raw.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const withoutExport = trimmed.startsWith("export ")
      ? trimmed.slice(7).trim()
      : trimmed;
    const eqIndex = withoutExport.indexOf("=");
    if (eqIndex <= 0) continue;
    const key = withoutExport.slice(0, eqIndex).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let value = withoutExport.slice(eqIndex + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"') && value.length >= 2) ||
      (value.startsWith("'") && value.endsWith("'") && value.length >= 2)
    ) {
      value = value.slice(1, -1);
    }
    parsed[key] = value;
  }
  return parsed;
}

export default function ProjectSecretsModal({
  projectId,
  projectName,
  workspaceStatus,
  isOpen,
  onClose,
  onSecretsChanged,
  onRestartRequired,
}: ProjectSecretsModalProps) {
  const [items, setItems] = useState<ProjectSecretItem[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [deletingKey, setDeletingKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [needsRestart, setNeedsRestart] = useState(false);
  const [isRestarting, setIsRestarting] = useState(false);

  const [entryMode, setEntryMode] = useState<"single" | "bulk">("single");
  const [keyInput, setKeyInput] = useState("");
  const [valueInput, setValueInput] = useState("");
  const [showValue, setShowValue] = useState(false);
  const [bulkInput, setBulkInput] = useState("");

  const handleCloseModal = useCallback(() => {
    setNeedsRestart(false);
    setError(null);
    onClose();
  }, [onClose]);

  useEffect(() => {
    if (!isOpen) return;
    let active = true;
    void Promise.resolve().then(async () => {
      if (!active) return;
      setIsLoading(true);
      setError(null);
      try {
        const resp = await listProjectSecrets(projectId);
        if (!active) return;
        setItems(resp.items);
        onSecretsChanged?.(resp.items.length);
      } catch (err) {
        if (!active) return;
        setError(err instanceof Error ? err.message : "Failed to load secrets.");
      } finally {
        if (active) setIsLoading(false);
      }
    });
    return () => {
      active = false;
    };
  }, [isOpen, onSecretsChanged, projectId]);

  useEffect(() => {
    if (!isOpen) return;
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !isSaving && !isRestarting) {
        handleCloseModal();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [handleCloseModal, isOpen, isRestarting, isSaving]);

  if (!isOpen) return null;

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    setError(null);

    let payload: Record<string, string> = {};
    if (entryMode === "single") {
      const cleanKey = keyInput.trim();
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(cleanKey)) {
        setError("Secret key must match [A-Za-z_][A-Za-z0-9_]* (e.g. OPENAI_API_KEY).");
        return;
      }
      payload = { [cleanKey]: valueInput };
    } else {
      payload = parseEnvBlock(bulkInput);
      if (Object.keys(payload).length === 0) {
        setError("Paste at least one valid KEY=VALUE line.");
        return;
      }
    }

    setIsSaving(true);
    try {
      const resp = await upsertProjectSecrets(projectId, payload);
      setItems(resp.items);
      onSecretsChanged?.(resp.items.length);
      setKeyInput("");
      setValueInput("");
      setBulkInput("");
      setNeedsRestart(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save secret.");
    } finally {
      setIsSaving(false);
    }
  }

  async function handleDelete(key: string) {
    setError(null);
    setDeletingKey(key);
    try {
      const resp = await deleteProjectSecret(projectId, key);
      setItems(resp.items);
      onSecretsChanged?.(resp.items.length);
      setNeedsRestart(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to delete '${key}'.`);
    } finally {
      setDeletingKey(null);
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="project-secrets-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-[#111827]/30 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !isSaving && !isRestarting) {
          handleCloseModal();
        }
      }}
    >
      <div className="w-full max-w-lg rounded-lg border border-[#E5E7EB] bg-white shadow-sm">
        <div className="flex items-center justify-between border-b border-[#E5E7EB] px-4 py-3">
          <div className="flex items-center gap-2 min-w-0">
            <KeyRound className="h-4 w-4 shrink-0 text-[#0891B2]" />
            <div className="min-w-0">
              <h2
                id="project-secrets-title"
                className="truncate text-sm font-semibold text-[#111827]"
              >
                Env Secrets · {projectName}
              </h2>
              <p className="text-[11px] text-[#64748B]">
                Encrypted at rest and injected into your isolated runtime on boot.
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Close Env Secrets"
            onClick={handleCloseModal}
            className="rounded p-1 text-[#64748B] hover:bg-[#F8FAFC] hover:text-[#111827]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-4 p-4">
          {error && (
            <div className="rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
              {error}
            </div>
          )}

          {needsRestart && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#A5F3FC] bg-[#ECFEFF] px-3 py-2 text-xs text-[#0E7490]">
              <span>
                Secrets updated. Restart or wake your workspace to inject the updated env vars.
              </span>
              {onRestartRequired && (
                <button
                  type="button"
                  disabled={isRestarting}
                  onClick={async () => {
                    setIsRestarting(true);
                    try {
                      await onRestartRequired();
                      setNeedsRestart(false);
                      onClose();
                    } finally {
                      setIsRestarting(false);
                    }
                  }}
                  className="inline-flex items-center gap-1 rounded border border-[#0891B2] bg-white px-2.5 py-1 text-[11px] font-medium text-[#0891B2] hover:bg-[#F0FDFA] disabled:opacity-50"
                >
                  <RefreshCw className={`h-3 w-3 ${isRestarting ? "animate-spin" : ""}`} />
                  <span>
                    {isRestarting
                      ? "Applying..."
                      : workspaceStatus === "sleeping"
                      ? "Wake & Apply"
                      : "Restart to Apply"}
                  </span>
                </button>
              )}
            </div>
          )}

          <div className="rounded-md border border-[#E5E7EB] bg-[#F8FAFC]">
            <div className="flex items-center justify-between border-b border-[#E5E7EB] px-3 py-2">
              <span className="inline-flex items-center gap-1 text-[11px] font-medium text-[#64748B]">
                <Lock className="h-3 w-3" />
                Stored variables ({items.length})
              </span>
              {isLoading && (
                <span className="text-[11px] text-[#64748B]">Loading...</span>
              )}
            </div>
            {items.length === 0 && !isLoading ? (
              <div className="px-3 py-4 text-center text-xs text-[#64748B]">
                No encrypted secrets configured for this project yet.
              </div>
            ) : (
              <ul className="max-h-48 divide-y divide-[#E5E7EB] overflow-y-auto bg-white">
                {items.map((item) => (
                  <li
                    key={item.id}
                    className="flex items-center justify-between gap-3 px-3 py-2 text-xs"
                  >
                    <span className="min-w-0 truncate font-mono font-medium text-[#111827]">
                      {item.key}
                    </span>
                    <div className="flex shrink-0 items-center gap-2">
                      <span className="font-mono text-[11px] text-[#64748B]">
                        {item.masked_value}
                      </span>
                      <button
                        type="button"
                        aria-label={`Delete ${item.key}`}
                        disabled={deletingKey === item.key}
                        onClick={() => void handleDelete(item.key)}
                        className="rounded p-1 text-[#64748B] hover:bg-[#FEF2F2] hover:text-[#DC2626] disabled:opacity-50"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <form onSubmit={handleSave} className="space-y-3">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-[#111827]">Add or update secret</span>
              <div className="inline-flex rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-0.5 text-[11px]">
                <button
                  type="button"
                  onClick={() => setEntryMode("single")}
                  className={`rounded px-2 py-0.5 font-medium transition-colors ${
                    entryMode === "single"
                      ? "bg-white text-[#111827] shadow-2xs"
                      : "text-[#64748B] hover:text-[#111827]"
                  }`}
                >
                  Key / Value
                </button>
                <button
                  type="button"
                  onClick={() => setEntryMode("bulk")}
                  className={`rounded px-2 py-0.5 font-medium transition-colors ${
                    entryMode === "bulk"
                      ? "bg-white text-[#111827] shadow-2xs"
                      : "text-[#64748B] hover:text-[#111827]"
                  }`}
                >
                  Paste .env
                </button>
              </div>
            </div>

            {entryMode === "single" ? (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <input
                  type="text"
                  value={keyInput}
                  onChange={(e) => setKeyInput(e.target.value.toUpperCase())}
                  placeholder="API_KEY"
                  aria-label="Secret key"
                  className="h-8 rounded-md border border-[#E5E7EB] bg-white px-2.5 font-mono text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
                />
                <div className="relative flex items-center">
                  <input
                    type={showValue ? "text" : "password"}
                    value={valueInput}
                    onChange={(e) => setValueInput(e.target.value)}
                    placeholder="Secret value"
                    aria-label="Secret value"
                    className="h-8 w-full rounded-md border border-[#E5E7EB] bg-white pl-2.5 pr-8 font-mono text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
                  />
                  <button
                    type="button"
                    aria-label={showValue ? "Hide secret value" : "Show secret value"}
                    onClick={() => setShowValue((prev) => !prev)}
                    className="absolute right-2 text-[#64748B] hover:text-[#111827]"
                  >
                    {showValue ? (
                      <EyeOff className="h-3.5 w-3.5" />
                    ) : (
                      <Eye className="h-3.5 w-3.5" />
                    )}
                  </button>
                </div>
              </div>
            ) : (
              <textarea
                rows={4}
                value={bulkInput}
                onChange={(e) => setBulkInput(e.target.value)}
                placeholder={"DATABASE_URL=postgres://...\nOPENAI_API_KEY=sk-..."}
                aria-label="Paste .env secrets"
                className="w-full rounded-md border border-[#E5E7EB] bg-white p-2.5 font-mono text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
              />
            )}

            <div className="flex items-center justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={handleCloseModal}
                className="h-8 rounded-md border border-[#E5E7EB] bg-white px-3 text-xs font-medium text-[#64748B] hover:text-[#111827]"
              >
                Close
              </button>
              <button
                type="submit"
                disabled={isSaving}
                className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937] disabled:opacity-50"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>{isSaving ? "Encrypting..." : "Save Secret"}</span>
              </button>
            </div>
          </form>
        </div>
      </div>
    </div>
  );
}
