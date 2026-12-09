"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { DiffEditor } from "@monaco-editor/react";
import { Columns2, FileCode2, RefreshCw, Rows2, Search } from "lucide-react";
import { apiFetch } from "../lib/auth-client";
import {
  BRANCHBOX_MONACO_THEME,
  defineBranchBoxMonacoTheme,
  ensureMonacoConfigured,
} from "../lib/monaco-setup";
import {
  DiffFileContent,
  DiffFileSummary,
  DiffResponse,
  DiffStatus,
  readApiJson,
} from "./types";

interface CodeDiffViewerProps {
  sessionId: string;
  baseBranch: string;
  compareBranch: string;
  diffSummary: DiffResponse | null;
  diffLoading: boolean;
  diffError: string | null;
  onRefreshDiff: () => void;
  snapshotId?: string;
  snapshotToken?: string | null;
}

function diffStatusBadge(status: DiffStatus): { letter: string; cls: string } {
  switch (status) {
    case "added":
      return {
        letter: "A",
        cls: "border-[#0891B2]/40 bg-[#0891B2]/10 text-[#0891B2]",
      };
    case "removed":
      return {
        letter: "D",
        cls: "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]",
      };
    case "renamed":
      return {
        letter: "R",
        cls: "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]",
      };
    case "modified":
    default:
      return {
        letter: "M",
        cls: "border-[#18181B]/25 bg-[#E4E4E7] text-[#18181B]",
      };
  }
}

export function CodeDiffViewer({
  sessionId,
  baseBranch,
  compareBranch,
  diffSummary,
  diffLoading,
  diffError,
  onRefreshDiff,
  snapshotId,
  snapshotToken,
}: CodeDiffViewerProps) {
  ensureMonacoConfigured();
  const [filterText, setFilterText] = useState("");
  const [selectedFile, setSelectedFile] = useState<DiffFileSummary | null>(null);
  const [renderSideBySide, setRenderSideBySide] = useState(true);
  const [fileContent, setFileContent] = useState<DiffFileContent | null>(null);
  const [fileLoading, setFileLoading] = useState(false);
  const [fileError, setFileError] = useState<string | null>(null);
  const [sidebarWidth, setSidebarWidth] = useState(260);
  const [isResizingSidebar, setIsResizingSidebar] = useState(false);

  const cacheRef = useRef<Map<string, DiffFileContent>>(new Map());
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!isResizingSidebar) return;
    const onMove = (e: MouseEvent) => {
      if (!rootRef.current) return;
      const rect = rootRef.current.getBoundingClientRect();
      const next = e.clientX - rect.left;
      setSidebarWidth(Math.min(480, Math.max(180, next)));
    };
    const stop = () => setIsResizingSidebar(false);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", stop);
    window.addEventListener("blur", stop);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", stop);
      window.removeEventListener("blur", stop);
    };
  }, [isResizingSidebar]);

  const files = useMemo(() => diffSummary?.files ?? [], [diffSummary]);

  const filteredFiles = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    if (!q) return files;
    return files.filter((f) => f.path.toLowerCase().includes(q));
  }, [files, filterText]);

  const activeFile = useMemo(
    () =>
      (selectedFile && files.find((f) => f.path === selectedFile.path)) || files[0] || null,
    [files, selectedFile]
  );

  useEffect(() => {
    if (!activeFile) {
      return;
    }

    const cacheKey = `${baseBranch}:${compareBranch}:${activeFile.path}`;
    const cached = cacheRef.current.get(cacheKey);
    if (cached) {
      let activeCache = true;
      void Promise.resolve().then(() => {
        if (activeCache) {
          setFileContent(cached);
          setFileError(null);
        }
      });
      return () => {
        activeCache = false;
      };
    }

    let cancelled = false;
    void (async () => {
      setFileLoading(true);
      setFileError(null);
      try {
        const params = new URLSearchParams({
          path: activeFile.path,
          base: baseBranch,
          compare: compareBranch,
        });
        if (activeFile.previous_path) {
          params.set("previous_path", activeFile.previous_path);
        }
        if (snapshotId && snapshotToken) {
          params.set("token", snapshotToken);
        }

        const fileDiffEndpoint = snapshotId
          ? `/api/snapshots/${snapshotId}/diff/file?${params.toString()}`
          : `/api/sessions/${sessionId}/diff/file?${params.toString()}`;

        const res = await apiFetch(fileDiffEndpoint);
        const content = await readApiJson<DiffFileContent>(res, "Failed to load file diff.");
        if (!cancelled) {
          cacheRef.current.set(cacheKey, content);
          setFileContent(content);
        }
      } catch (err) {
        if (!cancelled) {
          setFileError(err instanceof Error ? err.message : "Failed to load file contents.");
        }
      } finally {
        if (!cancelled) setFileLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [sessionId, snapshotId, snapshotToken, baseBranch, compareBranch, activeFile]);

  return (
    <div ref={rootRef} className="flex min-h-0 flex-1 flex-col bg-[#FFFFFF] md:flex-row">
      {isResizingSidebar && (
        <div className="fixed inset-0 z-50 cursor-col-resize select-none" />
      )}

      {/* Changed files sidebar */}
      <aside
        style={{ ["--diff-sidebar-w" as string]: `${sidebarWidth}px` }}
        className="flex h-56 w-full shrink-0 flex-col border-b border-[#E4E4E7] bg-[#F4F4F5] md:h-auto md:w-[var(--diff-sidebar-w)] md:border-b-0"
      >
        <div className="flex items-center justify-between border-b border-[#E4E4E7] bg-[#FFFFFF] px-3 py-2">
          <div className="flex items-center gap-1.5">
            <FileCode2 className="h-3.5 w-3.5 text-[#0891B2]" />
            <span className="text-xs font-semibold text-[#18181B]">Changed Files</span>
            <span className="rounded bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]">
              {files.length}
            </span>
          </div>
          <button
            type="button"
            onClick={onRefreshDiff}
            disabled={diffLoading}
            title="Refresh Git diff"
            className="rounded border border-[#E4E4E7] bg-[#FFFFFF] p-1 text-[#52525B] hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
          >
            <RefreshCw className={`h-3 w-3 ${diffLoading ? "animate-spin text-[#0891B2]" : ""}`} />
          </button>
        </div>

        <div className="border-b border-[#E4E4E7] p-2">
          <div className="relative flex items-center">
            <Search className="pointer-events-none absolute left-2 h-3.5 w-3.5 text-[#52525B]" />
            <input
              type="text"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              placeholder="Filter files..."
              className="h-7 w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] pl-7 pr-2 font-mono text-[11px] text-[#18181B] placeholder:text-[#52525B]/60 focus:border-[#0891B2] focus:outline-none"
            />
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-1.5">
          {diffLoading && !diffSummary ? (
            <div className="p-3 text-center text-xs text-[#52525B]">
              Loading Git diff...
            </div>
          ) : diffError ? (
            <div className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] p-2.5 text-[11px] text-[#B91C1C]">
              {diffError}
            </div>
          ) : filteredFiles.length === 0 ? (
            <div className="p-3 text-center text-xs text-[#52525B]">
              {files.length === 0
                ? "No differences between branches."
                : "No matching files."}
            </div>
          ) : (
            <div className="space-y-0.5">
              {filteredFiles.map((file) => {
                const active = activeFile?.path === file.path;
                const badge = diffStatusBadge(file.status);
                return (
                  <button
                    key={file.path}
                    type="button"
                    onClick={() => setSelectedFile(file)}
                    title={file.path}
                    className={`flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left transition-colors ${
                      active
                        ? "border border-[#0891B2]/40 bg-[#FFFFFF] text-[#18181B]"
                        : "border border-transparent text-[#52525B] hover:bg-[#FFFFFF]/80 hover:text-[#18181B]"
                    }`}
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <span
                        className={`inline-flex h-4 w-4 shrink-0 items-center justify-center rounded border font-mono text-[9.5px] font-semibold ${badge.cls}`}
                      >
                        {badge.letter}
                      </span>
                      <span className="truncate font-mono text-[11px]">{file.path}</span>
                    </div>
                    <span className="shrink-0 font-mono text-[10px]">
                      <span className="text-[#0891B2]">+{file.additions}</span>{" "}
                      <span className="text-[#B91C1C]">-{file.deletions}</span>
                    </span>
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {diffSummary && (
          <div className="border-t border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1.5 font-mono text-[10px] text-[#52525B]">
            source: {diffSummary.source} · ahead {diffSummary.ahead_by} / behind {diffSummary.behind_by}
          </div>
        )}
      </aside>

      {/* Resizable sidebar divider (desktop) */}
      <div
        role="separator"
        aria-orientation="vertical"
        onMouseDown={(e) => {
          e.preventDefault();
          setIsResizingSidebar(true);
        }}
        onDoubleClick={() => setSidebarWidth(260)}
        title="Drag to resize file tree · Double-click to reset"
        className={`group hidden w-1.5 shrink-0 cursor-col-resize items-center justify-center bg-[#E4E4E7] transition-colors hover:bg-[#0891B2] md:flex ${
          isResizingSidebar ? "bg-[#0891B2]" : ""
        }`}
      >
        <span
          className={`h-8 w-0.5 rounded-full transition-colors ${
            isResizingSidebar ? "bg-[#FFFFFF]" : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
          }`}
        />
      </div>

      {/* Main Monaco DiffEditor */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col bg-[#FFFFFF]">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-4 py-2">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate font-mono text-xs font-medium text-[#18181B]">
              {activeFile ? activeFile.path : "Select a changed file"}
            </span>
            {fileContent && (
              <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]">
                {fileContent.language}
              </span>
            )}
            {fileContent?.truncated && (
              <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]">
                truncated at 1 MB
              </span>
            )}
          </div>

          <div className="flex items-center gap-2">
            <span className="hidden font-mono text-[10.5px] text-[#52525B] lg:inline">
              {baseBranch} → {compareBranch}
            </span>
            <div className="inline-flex items-center rounded border border-[#E4E4E7] bg-[#F4F4F5] p-0.5">
              <button
                type="button"
                onClick={() => setRenderSideBySide(true)}
                className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10.5px] font-medium transition-colors ${
                  renderSideBySide
                    ? "bg-[#FFFFFF] text-[#0891B2]"
                    : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <Columns2 className="h-3 w-3" />
                Side-by-Side
              </button>
              <button
                type="button"
                onClick={() => setRenderSideBySide(false)}
                className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10.5px] font-medium transition-colors ${
                  !renderSideBySide
                    ? "bg-[#FFFFFF] text-[#0891B2]"
                    : "text-[#52525B] hover:text-[#18181B]"
                }`}
              >
                <Rows2 className="h-3 w-3" />
                Inline
              </button>
            </div>
          </div>
        </div>

        <div className="relative min-h-0 flex-1 bg-[#FFFFFF]">
          {!activeFile ? (
            <div className="flex h-full items-center justify-center text-xs text-[#52525B]">
              {files.length === 0
                ? "No changed files to compare between these branches."
                : "Choose a file from the sidebar to inspect its diff."}
            </div>
          ) : fileLoading ? (
            <div className="flex h-full items-center justify-center gap-2 text-xs text-[#52525B]">
              <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-[#0891B2] border-t-transparent" />
              Loading {activeFile.path}...
            </div>
          ) : fileError ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-4 py-3 text-xs text-[#B91C1C]">
                {fileError}
              </div>
            </div>
          ) : fileContent?.is_binary ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="rounded-lg border border-[#E4E4E7] bg-[#F4F4F5] px-6 py-5 text-center">
                <div className="font-mono text-xs font-medium text-[#18181B]">
                  Binary file not rendered in Monaco DiffEditor
                </div>
                <div className="mt-1 font-mono text-[11px] text-[#52525B]">
                  {activeFile.path} ({activeFile.status})
                </div>
              </div>
            </div>
          ) : fileContent ? (
            <DiffEditor
              key={`${activeFile.path}-${renderSideBySide ? "sbs" : "inline"}`}
              height="100%"
              language={fileContent.language}
              original={fileContent.original_content}
              modified={fileContent.modified_content}
              theme={BRANCHBOX_MONACO_THEME}
              beforeMount={(monaco) => {
                ensureMonacoConfigured();
                defineBranchBoxMonacoTheme(monaco);
              }}
              keepCurrentOriginalModel={true}
              keepCurrentModifiedModel={true}
              options={{
                readOnly: true,
                renderSideBySide,
                minimap: { enabled: false },
                scrollBeyondLastLine: false,
                fontSize: 12,
                automaticLayout: true,
              }}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
}
