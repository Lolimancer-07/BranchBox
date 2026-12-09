"use client";

import { FormEvent, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  FileCode2,
  FilePlus2,
  Folder,
  FolderOpen,
  FolderPlus,
  PanelLeftClose,
  Pencil,
  RefreshCw,
  Search,
  Trash2,
  X,
} from "lucide-react";
import type {
  WorkspaceEntryType,
  WorkspaceFileEntry,
  WorkspaceSearchMatch,
} from "../types";

interface FileExplorerProps {
  entries: WorkspaceFileEntry[];
  loading: boolean;
  error: string | null;
  expandedDirs: Record<string, boolean>;
  loadingDirs: Record<string, boolean>;
  selectedPath: string | null;
  activeTabPath: string | null;
  sidebarTab: "files" | "search";
  readOnly?: boolean;
  searchQuery: string;
  searchMatches: WorkspaceSearchMatch[];
  searchLoading: boolean;
  searchTruncated: boolean;
  searchError: string | null;
  onSidebarTabChange: (tab: "files" | "search") => void;
  onSearchQueryChange: (q: string) => void;
  onRunSearch: (q: string) => void;
  onRefreshTree: () => void;
  onToggleDir: (entry: WorkspaceFileEntry) => void;
  onSelectFile: (path: string, line?: number) => void;
  onCreateEntry: (path: string, type: WorkspaceEntryType) => Promise<boolean>;
  onRenameEntry: (oldPath: string, newPath: string) => Promise<boolean>;
  onDeleteEntry: (path: string) => Promise<boolean>;
  onCollapse: () => void;
  searchInputRef?: React.RefObject<HTMLInputElement | null>;
}

function formatGitBadge(status?: string | null): {
  label: string;
  cls: string;
} | null {
  const s = (status || "").trim();
  if (!s) return null;
  if (s === "??") {
    return { label: "U", cls: "text-[#16A34A]" };
  }
  if (s.includes("D")) {
    return { label: "D", cls: "text-[#DC2626]" };
  }
  if (s.includes("A")) {
    return { label: "A", cls: "text-[#0891B2]" };
  }
  if (s.includes("R")) {
    return { label: "R", cls: "text-[#0891B2]" };
  }
  return { label: "M", cls: "text-[#0E7490]" };
}

export function FileExplorer({
  entries,
  loading,
  error,
  expandedDirs,
  loadingDirs,
  selectedPath,
  activeTabPath,
  sidebarTab,
  readOnly = false,
  searchQuery,
  searchMatches,
  searchLoading,
  searchTruncated,
  searchError,
  onSidebarTabChange,
  onSearchQueryChange,
  onRunSearch,
  onRefreshTree,
  onToggleDir,
  onSelectFile,
  onCreateEntry,
  onRenameEntry,
  onDeleteEntry,
  onCollapse,
  searchInputRef,
}: FileExplorerProps) {
  const [creatingType, setCreatingType] = useState<WorkspaceEntryType | null>(null);
  const [createParentPath, setCreateParentPath] = useState<string>("");
  const [createName, setCreateName] = useState<string>("");
  const [creatingBusy, setCreatingBusy] = useState(false);

  const [renamingPath, setRenamingPath] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState<string>("");
  const selectionScope = `${selectedPath ?? ""}\0${activeTabPath ?? ""}`;
  const [confirmDeleteState, setConfirmDeleteState] = useState<{
    path: string;
    scope: string;
  } | null>(null);
  const confirmDeletePath =
    confirmDeleteState && confirmDeleteState.scope === selectionScope
      ? confirmDeleteState.path
      : null;

  const startCreate = (type: WorkspaceEntryType) => {
    if (readOnly) return;
    onSidebarTabChange("files");
    // Determine parent directory from current selection
    let parent = "";
    if (selectedPath) {
      const idx = selectedPath.lastIndexOf("/");
      const isSelectedDir = Boolean(expandedDirs[selectedPath]);
      if (isSelectedDir) {
        parent = selectedPath;
      } else if (idx > 0) {
        parent = selectedPath.slice(0, idx);
      }
    }
    setCreateParentPath(parent);
    setCreatingType(type);
    setCreateName("");
    setRenamingPath(null);
  };

  const handleSubmitCreate = async (e: FormEvent) => {
    e.preventDefault();
    const clean = createName.trim().replace(/^\/+|\/+$/g, "");
    if (!clean || !creatingType || creatingBusy) return;
    const fullPath = createParentPath ? `${createParentPath}/${clean}` : clean;
    setCreatingBusy(true);
    try {
      const ok = await onCreateEntry(fullPath, creatingType);
      if (ok) {
        setCreatingType(null);
        setCreateName("");
      }
    } finally {
      setCreatingBusy(false);
    }
  };

  const handleSubmitRename = async (e: FormEvent, oldPath: string) => {
    e.preventDefault();
    const clean = renameValue.trim().replace(/^\/+|\/+$/g, "");
    if (!clean) {
      setRenamingPath(null);
      return;
    }
    const idx = oldPath.lastIndexOf("/");
    const parent = idx > 0 ? oldPath.slice(0, idx) : "";
    const newPath = parent ? `${parent}/${clean}` : clean;
    if (newPath === oldPath) {
      setRenamingPath(null);
      return;
    }
    const ok = await onRenameEntry(oldPath, newPath);
    if (ok) {
      setRenamingPath(null);
    }
  };

  const renderEntryRow = (entry: WorkspaceFileEntry, depth: number) => {
    const isDir = entry.type === "dir";
    const isExpanded = Boolean(expandedDirs[entry.path]);
    const isSelected = activeTabPath === entry.path || selectedPath === entry.path;
    const isRenaming = renamingPath === entry.path;
    const isConfirmingDelete = confirmDeletePath === entry.path;
    const gitBadge = formatGitBadge(entry.git_status);

    return (
      <div key={entry.path}>
        {isRenaming ? (
          <form
            onSubmit={(e) => void handleSubmitRename(e, entry.path)}
            style={{ paddingLeft: `${8 + depth * 12}px` }}
            className="flex items-center gap-1 pr-2 py-0.5"
          >
            <input
              type="text"
              autoFocus
              aria-label={`Rename ${entry.name}`}
              value={renameValue}
              onChange={(e) => setRenameValue(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  setRenamingPath(null);
                }
              }}
              className="h-6 min-w-0 flex-1 rounded border border-[#0891B2] bg-[#FFFFFF] px-1.5 font-mono text-[11.5px] text-[#111827] focus:outline-none"
            />
            <button
              type="submit"
              aria-label="Confirm rename"
              className="inline-flex h-5 w-5 items-center justify-center rounded text-[#0891B2] hover:bg-[#ECFEFF]"
            >
              <Check className="h-3 w-3" />
            </button>
            <button
              type="button"
              aria-label="Cancel rename"
              onClick={() => setRenamingPath(null)}
              className="inline-flex h-5 w-5 items-center justify-center rounded text-[#64748B] hover:bg-[#E5E7EB]"
            >
              <X className="h-3 w-3" />
            </button>
          </form>
        ) : (
          <div
            style={{ paddingLeft: `${8 + depth * 12}px` }}
            className={`group flex h-7 items-center justify-between gap-1 pr-1.5 text-[12px] transition-colors ${
              isSelected
                ? "bg-[#ECFEFF] text-[#0E7490] font-medium"
                : "text-[#111827] hover:bg-[#F1F5F9]"
            }`}
          >
            <button
              type="button"
              onClick={() => (isDir ? onToggleDir(entry) : onSelectFile(entry.path))}
              title={entry.path}
              className="flex min-w-0 flex-1 items-center gap-1.5 py-1 text-left focus:outline-none"
            >
              {isDir ? (
                <>
                  {loadingDirs[entry.path] ? (
                    <span className="h-3 w-3 shrink-0 animate-spin rounded-full border border-[#0891B2] border-t-transparent" />
                  ) : isExpanded ? (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[#64748B]" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[#64748B]" />
                  )}
                  {isExpanded ? (
                    <FolderOpen className="h-3.5 w-3.5 shrink-0 text-[#0891B2]" />
                  ) : (
                    <Folder className="h-3.5 w-3.5 shrink-0 text-[#64748B]" />
                  )}
                </>
              ) : (
                <>
                  <span className="w-3.5 shrink-0" />
                  <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#64748B]" />
                </>
              )}
              <span className="truncate font-mono text-[11.5px]">{entry.name}</span>
            </button>

            <div className="flex shrink-0 items-center gap-0.5">
              {gitBadge && (
                <span
                  title={`Git status: ${entry.git_status}`}
                  className={`mr-0.5 font-mono text-[10px] font-semibold ${gitBadge.cls}`}
                >
                  {gitBadge.label}
                </span>
              )}

              {!readOnly && (
                isConfirmingDelete ? (
                  <div className="flex items-center gap-0.5">
                    <button
                      type="button"
                      onClick={() => {
                        setConfirmDeleteState(null);
                        void onDeleteEntry(entry.path);
                      }}
                      aria-label={`Confirm delete ${entry.name}`}
                      className="rounded bg-[#DC2626] px-1.5 py-0.5 text-[10px] font-medium text-[#FFFFFF] hover:bg-[#B91C1C]"
                    >
                      Del
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmDeleteState(null)}
                      aria-label={`Cancel delete ${entry.name}`}
                      className="rounded px-1 py-0.5 text-[10px] text-[#64748B] hover:bg-[#E5E7EB]"
                    >
                      No
                    </button>
                  </div>
                ) : (
                  <div className="hidden items-center gap-0.5 group-hover:flex group-focus-within:flex">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        setRenamingPath(entry.path);
                        setRenameValue(entry.name);
                      }}
                      aria-label={`Rename ${entry.path}`}
                      title="Rename"
                      className="inline-flex h-5 w-5 items-center justify-center rounded text-[#64748B] hover:bg-[#E5E7EB] hover:text-[#111827]"
                    >
                      <Pencil className="h-3 w-3" />
                    </button>
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        setConfirmDeleteState({ path: entry.path, scope: selectionScope });
                      }}
                      aria-label={`Delete ${entry.path}`}
                      title="Delete"
                      className="inline-flex h-5 w-5 items-center justify-center rounded text-[#64748B] hover:bg-[#FEE2E2] hover:text-[#DC2626]"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                )
              )}
            </div>
          </div>
        )}

        {isDir && isExpanded && entry.children && (
          <div>{entry.children.map((child) => renderEntryRow(child, depth + 1))}</div>
        )}
      </div>
    );
  };

  return (
    <aside
      aria-label="Workspace file explorer"
      className="flex h-full w-60 shrink-0 flex-col border-r border-[#E5E7EB] bg-[#F8FAFC]"
    >
      {/* Header Tabs + File Actions */}
      <div className="flex h-9 shrink-0 items-center justify-between border-b border-[#E5E7EB] px-2">
        <div className="inline-flex items-center rounded border border-[#E5E7EB] bg-[#FFFFFF] p-0.5">
          <button
            type="button"
            onClick={() => onSidebarTabChange("files")}
            className={`rounded px-2 py-0.5 text-[11px] font-medium transition-colors ${
              sidebarTab === "files"
                ? "bg-[#ECFEFF] text-[#0E7490]"
                : "text-[#64748B] hover:text-[#111827]"
            }`}
          >
            Files
          </button>
          <button
            type="button"
            onClick={() => onSidebarTabChange("search")}
            title="Search in workspace (Ctrl+Shift+F)"
            className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-medium transition-colors ${
              sidebarTab === "search"
                ? "bg-[#ECFEFF] text-[#0E7490]"
                : "text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <Search className="h-3 w-3" />
            <span>Search</span>
          </button>
        </div>

        <div className="flex items-center gap-0.5">
          {!readOnly && (
            <>
              <button
                type="button"
                onClick={() => startCreate("file")}
                aria-label="New file"
                title="New File"
                className="inline-flex h-6 w-6 items-center justify-center rounded text-[#64748B] hover:bg-[#E5E7EB] hover:text-[#111827]"
              >
                <FilePlus2 className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={() => startCreate("dir")}
                aria-label="New folder"
                title="New Folder"
                className="inline-flex h-6 w-6 items-center justify-center rounded text-[#64748B] hover:bg-[#E5E7EB] hover:text-[#111827]"
              >
                <FolderPlus className="h-3.5 w-3.5" />
              </button>
            </>
          )}
          <button
            type="button"
            onClick={onRefreshTree}
            aria-label="Refresh file tree"
            title="Refresh Explorer"
            className="inline-flex h-6 w-6 items-center justify-center rounded text-[#64748B] hover:bg-[#E5E7EB] hover:text-[#111827]"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin text-[#0891B2]" : ""}`} />
          </button>
          <button
            type="button"
            onClick={onCollapse}
            aria-label="Collapse file explorer"
            title="Hide Explorer"
            className="inline-flex h-6 w-6 items-center justify-center rounded text-[#64748B] hover:bg-[#E5E7EB] hover:text-[#111827]"
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* Inline Create Form */}
      {sidebarTab === "files" && creatingType && (
        <form
          onSubmit={(e) => void handleSubmitCreate(e)}
          className="border-b border-[#E5E7EB] bg-[#FFFFFF] p-2"
        >
          <div className="mb-1 flex items-center justify-between text-[10.5px] text-[#64748B]">
            <span className="truncate font-mono">
              New {creatingType === "dir" ? "folder" : "file"} in{" "}
              {createParentPath || "/workspace"}
            </span>
          </div>
          <div className="flex items-center gap-1">
            <input
              type="text"
              autoFocus
              aria-label={creatingType === "dir" ? "New folder path" : "New file path"}
              placeholder={creatingType === "dir" ? "components/ui" : "src/hello.ts"}
              value={createName}
              onChange={(e) => setCreateName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  setCreatingType(null);
                  setCreateName("");
                }
              }}
              className="h-7 min-w-0 flex-1 rounded border border-[#0891B2] bg-[#FFFFFF] px-2 font-mono text-[11.5px] text-[#111827] focus:outline-none"
            />
            <button
              type="submit"
              disabled={creatingBusy}
              aria-label="Create entry"
              className="inline-flex h-7 items-center rounded bg-[#0891B2] px-2 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
            >
              Add
            </button>
            <button
              type="button"
              onClick={() => setCreatingType(null)}
              aria-label="Cancel create"
              className="inline-flex h-7 w-7 items-center justify-center rounded border border-[#E5E7EB] text-[#64748B] hover:text-[#111827]"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        </form>
      )}

      {/* Body */}
      {sidebarTab === "files" ? (
        <div className="min-h-0 flex-1 overflow-y-auto py-1">
          {error ? (
            <div className="m-2 rounded border border-[#FECACA] bg-[#FEF2F2] px-2.5 py-2 text-[11px] text-[#B91C1C]">
              {error}
            </div>
          ) : loading && entries.length === 0 ? (
            <div className="px-3 py-4 text-[11.5px] text-[#64748B]">Loading files...</div>
          ) : entries.length === 0 ? (
            <div className="px-3 py-4 text-[11.5px] text-[#64748B]">
              Workspace directory is empty.
            </div>
          ) : (
            entries.map((entry) => renderEntryRow(entry, 0))
          )}
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              onRunSearch(searchQuery);
            }}
            className="border-b border-[#E5E7EB] bg-[#FFFFFF] p-2"
          >
            <div className="flex items-center gap-1 rounded border border-[#E5E7EB] bg-[#FFFFFF] px-2 focus-within:border-[#0891B2]">
              <Search className="h-3.5 w-3.5 shrink-0 text-[#64748B]" />
              <input
                ref={searchInputRef}
                type="text"
                aria-label="Search workspace files"
                placeholder="Search filenames or text..."
                value={searchQuery}
                onChange={(e) => onSearchQueryChange(e.target.value)}
                className="h-7 min-w-0 flex-1 bg-transparent font-mono text-[11.5px] text-[#111827] placeholder-[#94A3B8] focus:outline-none"
              />
              {searchQuery && (
                <button
                  type="button"
                  aria-label="Clear search"
                  onClick={() => onSearchQueryChange("")}
                  className="text-[#64748B] hover:text-[#111827]"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
          </form>

          <div className="min-h-0 flex-1 overflow-y-auto py-1">
            {searchError && (
              <div className="m-2 rounded border border-[#FECACA] bg-[#FEF2F2] px-2.5 py-2 text-[11px] text-[#B91C1C]">
                {searchError}
              </div>
            )}
            {searchLoading ? (
              <div className="px-3 py-4 text-[11.5px] text-[#64748B]">Searching workspace...</div>
            ) : searchQuery.trim() && searchMatches.length === 0 && !searchError ? (
              <div className="px-3 py-4 text-[11.5px] text-[#64748B]">
                No matches for &ldquo;{searchQuery}&rdquo;.
              </div>
            ) : !searchQuery.trim() ? (
              <div className="px-3 py-4 text-[11.5px] text-[#64748B]">
                Type text or filename and press Enter.
              </div>
            ) : (
              <div className="space-y-0.5 px-1">
                {searchMatches.map((m, idx) => (
                  <button
                    key={`${m.path}:${m.line_number ?? "file"}:${idx}`}
                    type="button"
                    onClick={() => onSelectFile(m.path, m.line_number ?? undefined)}
                    className="flex w-full flex-col rounded px-2 py-1.5 text-left transition-colors hover:bg-[#ECFEFF]"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-[11px] font-medium text-[#0E7490]">
                        {m.path}
                      </span>
                      {m.line_number ? (
                        <span className="shrink-0 font-mono text-[10px] text-[#64748B]">
                          :{m.line_number}
                        </span>
                      ) : (
                        <span className="shrink-0 font-mono text-[10px] text-[#64748B]">file</span>
                      )}
                    </div>
                    {m.match_type === "content" && (
                      <span className="mt-0.5 truncate font-mono text-[10.5px] text-[#64748B]">
                        {m.line_text.trim()}
                      </span>
                    )}
                  </button>
                ))}
                {searchTruncated && (
                  <div className="px-2 py-1 text-[10px] text-[#64748B]">
                    Showing top matches. Narrow query for more.
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </aside>
  );
}
