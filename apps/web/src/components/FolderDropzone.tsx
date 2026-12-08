"use client";

import { ChangeEvent, DragEvent, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronUp,
  FileArchive,
  FolderOpen,
  Play,
  ShieldAlert,
  SlidersHorizontal,
  Upload,
  X,
} from "lucide-react";
import {
  CollectedSelection,
  FolderUploadError,
  collectDroppedEntries,
  collectFileListEntries,
  formatBytes,
  packFolderToZip,
  uploadProjectArchive,
} from "../lib/folder-upload";
import {
  OverridesDraft,
  OverridesEditor,
  createEmptyOverridesDraft,
  serializeOverridesDraft,
} from "./OverridesEditor";
import { SandboxSession } from "./types";

interface FolderDropzoneProps {
  onSessionCreated: (session: SandboxSession) => void;
  beforeLaunch?: () => Promise<void>;
  compact?: boolean;
}

type UploadPhase = "idle" | "scanning" | "packing" | "uploading";

export function FolderDropzone({
  onSessionCreated,
  beforeLaunch,
  compact = false,
}: FolderDropzoneProps) {
  const [dragOver, setDragOver] = useState(false);
  const [selection, setSelection] = useState<CollectedSelection | null>(null);
  const [projectName, setProjectName] = useState("");
  const [phase, setPhase] = useState<UploadPhase>("idle");
  const [uploadPercent, setUploadPercent] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [showOverrides, setShowOverrides] = useState(false);
  const [overridesDraft, setOverridesDraft] = useState<OverridesDraft>(() =>
    createEmptyOverridesDraft()
  );

  const dragDepthRef = useRef(0);
  const folderInputRef = useRef<HTMLInputElement | null>(null);
  const zipInputRef = useRef<HTMLInputElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const hasCustomOverrides = useMemo(
    () => serializeOverridesDraft(overridesDraft).overrides !== null,
    [overridesDraft]
  );

  const isBusy = phase !== "idle";

  const setFolderInputAttributes = (el: HTMLInputElement | null) => {
    folderInputRef.current = el;
    if (el) {
      el.setAttribute("webkitdirectory", "");
      el.setAttribute("directory", "");
    }
  };

  const applySelection = (collected: CollectedSelection) => {
    setSelection(collected);
    setProjectName(collected.projectName);
    setError(null);
  };

  const handleClearSelection = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setSelection(null);
    setProjectName("");
    setPhase("idle");
    setUploadPercent(0);
    setError(null);
    setShowOverrides(false);
    setOverridesDraft(createEmptyOverridesDraft());
    if (folderInputRef.current) folderInputRef.current.value = "";
    if (zipInputRef.current) zipInputRef.current.value = "";
  };

  const handleDragEnter = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    dragDepthRef.current += 1;
    setDragOver(true);
  };

  const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    if (!dragOver) setDragOver(true);
  };

  const handleDragLeave = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setDragOver(false);
    }
  };

  const handleDrop = async (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    dragDepthRef.current = 0;
    setDragOver(false);
    if (isBusy) return;

    setError(null);
    setPhase("scanning");
    try {
      const collected = await collectDroppedEntries(e.dataTransfer);
      applySelection(collected);
    } catch (err) {
      setSelection(null);
      setError(err instanceof Error ? err.message : "Could not read dropped folder or archive.");
    } finally {
      setPhase("idle");
    }
  };

  const handleInputChange = async (e: ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (!files || files.length === 0 || isBusy) return;

    setError(null);
    setPhase("scanning");
    try {
      const collected = await collectFileListEntries(files);
      applySelection(collected);
    } catch (err) {
      setSelection(null);
      setError(err instanceof Error ? err.message : "Could not read selected files.");
    } finally {
      setPhase("idle");
      e.target.value = "";
    }
  };

  const handleCancelLaunch = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setPhase("idle");
    setUploadPercent(0);
  };

  const handleLaunchLocal = async () => {
    if (!selection || isBusy) return;

    const serialized = serializeOverridesDraft(overridesDraft);
    if (serialized.error) {
      setError(serialized.error);
      return;
    }

    const effectiveName = projectName.trim() || selection.projectName || "local-project";
    const controller = new AbortController();
    abortRef.current = controller;
    setError(null);
    setUploadPercent(0);

    try {
      let archiveBlob: Blob;
      if (selection.kind === "folder") {
        setPhase("packing");
        const packed = await packFolderToZip(selection, { signal: controller.signal });
        archiveBlob = packed.zipBlob;
      } else {
        archiveBlob = selection.zipFile;
      }

      if (beforeLaunch) {
        await beforeLaunch();
      }

      setPhase("uploading");
      const session = await uploadProjectArchive({
        archive: archiveBlob,
        projectName: effectiveName,
        overrides: serialized.overrides,
        onProgress: (pct) => setUploadPercent(pct),
        signal: controller.signal,
      });

      setPhase("idle");
      onSessionCreated(session);
    } catch (err) {
      if (err instanceof FolderUploadError && err.code === "aborted") {
        setPhase("idle");
        setUploadPercent(0);
        return;
      }
      setPhase("idle");
      setUploadPercent(0);
      setError(err instanceof Error ? err.message : "Failed to launch local sandbox.");
    } finally {
      abortRef.current = null;
    }
  };

  const summaryText = useMemo(() => {
    if (!selection) return "";
    if (selection.kind === "zip") {
      return `${selection.zipFile.name} · ${formatBytes(selection.compressedBytes)} zip`;
    }
    const fileLabel = `${selection.entries.length} ${selection.entries.length === 1 ? "file" : "files"}`;
    const sizeLabel = formatBytes(selection.totalScannedBytes);
    const skippedDirsPreview = selection.skippedDirs.slice(0, 3).join(", ");
    const extraDirs = selection.skippedDirs.length > 3 ? `, +${selection.skippedDirs.length - 3}` : "";
    const skippedSuffix =
      selection.skippedDirs.length > 0 ? ` (skipped ${skippedDirsPreview}${extraDirs})` : "";
    return `${fileLabel} · ${sizeLabel} source${skippedSuffix}`;
  }, [selection]);

  const phaseLabel =
    phase === "scanning"
      ? "Scanning..."
      : phase === "packing"
      ? "Packing..."
      : phase === "uploading"
      ? `Uploading ${uploadPercent}%...`
      : "Launch Local Sandbox";

  return (
    <div className="flex flex-col gap-2.5">
      <input
        ref={setFolderInputAttributes}
        type="file"
        multiple
        onChange={(e) => void handleInputChange(e)}
        aria-label="Choose local project folder"
        className="sr-only"
      />
      <input
        ref={zipInputRef}
        type="file"
        accept=".zip,application/zip"
        onChange={(e) => void handleInputChange(e)}
        aria-label="Choose local zip archive"
        className="sr-only"
      />

      {!selection ? (
        <div
          role="region"
          aria-label="Local folder or archive dropzone"
          onDragEnter={handleDragEnter}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={(e) => void handleDrop(e)}
          className={`flex flex-col items-center justify-between gap-3 rounded-xl border border-dashed px-4 py-3.5 transition-colors duration-100 sm:flex-row ${
            dragOver
              ? "border-[#0891B2] bg-[#ECFEFF]"
              : "border-[#CBD5E1] bg-[#F8FAFC] hover:border-[#94A3B8] hover:bg-[#FFFFFF]"
          }`}
        >
          <div className="flex min-w-0 items-center gap-3 text-left">
            <div
              className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border ${
                dragOver
                  ? "border-[#A5F3FC] bg-[#FFFFFF] text-[#0891B2]"
                  : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B]"
              }`}
            >
              <Upload className="h-4 w-4" aria-hidden="true" />
            </div>
            <div className="min-w-0">
              <p className="text-[12.5px] font-medium text-[#111827]">
                {phase === "scanning"
                  ? "Scanning local project files..."
                  : dragOver
                  ? "Drop folder or .zip to stage upload"
                  : "Drop a local project folder or .zip archive"}
              </p>
              <p className="font-mono text-[10.5px] text-[#64748B]">
                Skips node_modules, .git &amp; .env secrets · max 50 MB zip
              </p>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            <button
              type="button"
              disabled={isBusy}
              onClick={() => folderInputRef.current?.click()}
              className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-3 text-[12px] font-medium text-[#111827] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
            >
              <FolderOpen className="h-3.5 w-3.5 text-[#0891B2]" aria-hidden="true" />
              <span>Choose Folder</span>
            </button>
            <button
              type="button"
              disabled={isBusy}
              onClick={() => zipInputRef.current?.click()}
              className="inline-flex h-8 items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-3 text-[12px] font-medium text-[#64748B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
            >
              <FileArchive className="h-3.5 w-3.5 text-[#64748B]" aria-hidden="true" />
              <span>Choose .zip</span>
            </button>
          </div>
        </div>
      ) : (
        <div className="overflow-hidden rounded-xl border border-[#E5E7EB] bg-[#FFFFFF]">
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
            <div className="flex min-w-0 flex-1 items-center gap-3">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-[#A5F3FC] bg-[#ECFEFF] text-[#0891B2]">
                {selection.kind === "zip" ? (
                  <FileArchive className="h-4 w-4" aria-hidden="true" />
                ) : (
                  <FolderOpen className="h-4 w-4" aria-hidden="true" />
                )}
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    value={projectName}
                    onChange={(e) => setProjectName(e.target.value)}
                    disabled={isBusy}
                    aria-label="Local project name"
                    placeholder="local-project"
                    className="h-7 min-w-0 flex-1 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-2 font-mono text-[12px] font-medium text-[#111827] focus:border-[#0891B2] focus:bg-[#FFFFFF] focus:outline-none disabled:opacity-60"
                  />
                  <span className="shrink-0 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 font-mono text-[10px] text-[#64748B]">
                    local upload
                  </span>
                </div>
                <p className="mt-1 truncate font-mono text-[11px] text-[#64748B]">{summaryText}</p>
              </div>
            </div>

            <div className="flex shrink-0 items-center gap-2">
              {!isBusy && (
                <button
                  type="button"
                  onClick={handleClearSelection}
                  aria-label="Clear selected local project"
                  title="Clear selection"
                  className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] transition-colors hover:border-[#DC2626]/40 hover:text-[#DC2626]"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              )}

              {isBusy && (
                <button
                  type="button"
                  onClick={handleCancelLaunch}
                  className="inline-flex h-8 items-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF] px-2.5 text-[12px] font-medium text-[#64748B] hover:border-[#DC2626]/40 hover:text-[#DC2626]"
                >
                  Cancel
                </button>
              )}

              <button
                type="button"
                disabled={isBusy}
                onClick={() => void handleLaunchLocal()}
                className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#0891B2] px-3.5 text-[12px] font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:cursor-not-allowed disabled:opacity-80"
              >
                {isBusy ? (
                  <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-[#FFFFFF] border-t-transparent" />
                ) : (
                  <Play className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                <span>{phaseLabel}</span>
              </button>
            </div>
          </div>

          {isBusy && (
            <div className="h-1 w-full bg-[#E5E7EB]" role="progressbar" aria-valuenow={uploadPercent} aria-valuemin={0} aria-valuemax={100}>
              <div
                className="h-full bg-[#0891B2] transition-[width] duration-150"
                style={{ width: `${phase === "uploading" ? uploadPercent : phase === "packing" ? 20 : 10}%` }}
              />
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[#E5E7EB] bg-[#F8FAFC] px-4 py-1.5">
            {selection.kind === "folder" && selection.skippedEnvFiles.length > 0 ? (
              <button
                type="button"
                onClick={() => setShowOverrides(true)}
                className="inline-flex items-center gap-1.5 rounded border border-[#FDE68A] bg-[#FFFBEB] px-2 py-0.5 text-[11px] font-medium text-[#92400E] hover:border-[#F59E0B]"
              >
                <ShieldAlert className="h-3 w-3 shrink-0 text-[#D97706]" aria-hidden="true" />
                <span>Skipped .env for safety — add secrets in Overrides</span>
              </button>
            ) : (
              <span className="font-mono text-[10.5px] text-[#64748B]">
                Builds directly in isolated sandbox without Git push
              </span>
            )}

            <button
              type="button"
              onClick={() => setShowOverrides((v) => !v)}
              disabled={isBusy}
              className={`inline-flex items-center gap-1 rounded-sm text-[11.5px] font-medium transition-colors hover:underline ${
                hasCustomOverrides || showOverrides
                  ? "text-[#0E7490]"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <SlidersHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{hasCustomOverrides ? "Local Overrides active" : "Build & Env Overrides"}</span>
              {showOverrides ? (
                <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" />
              ) : (
                <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
              )}
            </button>
          </div>
        </div>
      )}

      {selection && showOverrides && (
        <OverridesEditor
          draft={overridesDraft}
          onChange={setOverridesDraft}
          compact={compact}
        />
      )}

      {error && (
        <div
          role="alert"
          className="flex items-center justify-between rounded-md border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-1.5 text-xs text-[#B91C1C]"
        >
          <span>{error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            className="ml-4 font-mono text-[11px] underline"
          >
            dismiss
          </button>
        </div>
      )}
    </div>
  );
}
