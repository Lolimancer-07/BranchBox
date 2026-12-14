"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Lock, Play } from "lucide-react";
import {
  createWorkspaceEntry,
  deleteWorkspaceEntry,
  fetchWorkspaceFileContent,
  fetchWorkspaceFileDiff,
  fetchWorkspaceTree,
  renameWorkspaceEntry,
  saveWorkspaceFileContent,
  searchWorkspaceFiles,
  WorkspaceFileApiError,
} from "../../lib/workspace-files-client";
import type {
  WorkspaceEntryType,
  WorkspaceFileEntry,
  WorkspaceSearchMatch,
} from "../types";
import { CodeEditorPane } from "./CodeEditorPane";
import { FileExplorer } from "./FileExplorer";
import { QuickOpenModal } from "./QuickOpenModal";
import type { OpenIdeTab } from "./types";

interface WorkspaceIdeWorkbenchProps {
  projectId: string;
  workspaceStatus?: string | null;
  readOnly?: boolean;
  onFileSaved?: () => void;
  onWakeProject?: () => Promise<void> | void;
  isWakingProject?: boolean;
  ideFile?: string | null;
  ideLine?: number | null;
}

function replaceDirChildren(
  entries: WorkspaceFileEntry[],
  dirPath: string,
  children: WorkspaceFileEntry[]
): WorkspaceFileEntry[] {
  return entries.map((entry) => {
    if (entry.path === dirPath && entry.type === "dir") {
      return { ...entry, children, has_children: children.length > 0 };
    }
    if (entry.children && dirPath.startsWith(`${entry.path}/`)) {
      return {
        ...entry,
        children: replaceDirChildren(entry.children, dirPath, children),
      };
    }
    return entry;
  });
}

function findEntry(entries: WorkspaceFileEntry[], targetPath: string): WorkspaceFileEntry | null {
  for (const item of entries) {
    if (item.path === targetPath) return item;
    if (item.children) {
      const nested = findEntry(item.children, targetPath);
      if (nested) return nested;
    }
  }
  return null;
}

export function WorkspaceIdeWorkbench({
  projectId,
  workspaceStatus,
  readOnly = false,
  onFileSaved,
  onWakeProject,
  isWakingProject = false,
  ideFile,
  ideLine,
}: WorkspaceIdeWorkbenchProps) {
  const [treeEntries, setTreeEntries] = useState<WorkspaceFileEntry[]>([]);
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState<string | null>(null);
  const [sleepingRequired, setSleepingRequired] = useState(false);

  const [expandedDirs, setExpandedDirs] = useState<Record<string, boolean>>({});
  const [loadingDirs, setLoadingDirs] = useState<Record<string, boolean>>({});
  const [selectedPath, setSelectedPath] = useState<string | null>(null);

  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [sidebarTab, setSidebarTab] = useState<"files" | "search">("files");
  const [searchQuery, setSearchQuery] = useState("");
  const [searchMatches, setSearchMatches] = useState<WorkspaceSearchMatch[]>([]);
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchTruncated, setSearchTruncated] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);

  const [openTabs, setOpenTabs] = useState<OpenIdeTab[]>([]);
  const [activeTabPath, setActiveTabPath] = useState<string | null>(null);
  const [autoSave, setAutoSave] = useState(false);
  const [wordWrap, setWordWrap] = useState(false);
  const [saveFeedback, setSaveFeedback] = useState<"idle" | "saving" | "saved" | "error">("idle");
  const [conflictPath, setConflictPath] = useState<string | null>(null);
  const [quickOpenVisible, setQuickOpenVisible] = useState(false);

  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const savedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const autoSaveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastIdeTargetRef = useRef<string | null>(null);

  const activeTab = useMemo(
    () => openTabs.find((t) => t.path === activeTabPath) ?? null,
    [openTabs, activeTabPath]
  );

  const handleApiError = useCallback((err: unknown): string => {
    if (err instanceof WorkspaceFileApiError && err.status === 409) {
      const msg = err.message.toLowerCase();
      if (msg.includes("sleeping") || msg.includes("stopped") || msg.includes("wake")) {
        setSleepingRequired(true);
      }
    }
    return err instanceof Error ? err.message : "Workspace file operation failed.";
  }, []);

  const loadRootTree = useCallback(async () => {
    setTreeLoading(true);
    setTreeError(null);
    try {
      const res = await fetchWorkspaceTree(projectId, "", 2);
      setTreeEntries(res.entries);
      setSleepingRequired(false);
    } catch (err) {
      setTreeError(handleApiError(err));
    } finally {
      setTreeLoading(false);
    }
  }, [projectId, handleApiError]);

  useEffect(() => {
    void loadRootTree();
  }, [loadRootTree, workspaceStatus]);

  const loadDirectoryChildren = useCallback(
    async (dirPath: string) => {
      setLoadingDirs((prev) => ({ ...prev, [dirPath]: true }));
      try {
        const res = await fetchWorkspaceTree(projectId, dirPath, 2);
        setTreeEntries((prev) => replaceDirChildren(prev, dirPath, res.entries));
      } catch (err) {
        setTreeError(handleApiError(err));
      } finally {
        setLoadingDirs((prev) => ({ ...prev, [dirPath]: false }));
      }
    },
    [projectId, handleApiError]
  );

  const handleToggleDir = useCallback(
    (entry: WorkspaceFileEntry) => {
      setSelectedPath(entry.path);
      const nextOpen = !expandedDirs[entry.path];
      setExpandedDirs((prev) => ({ ...prev, [entry.path]: !prev[entry.path] }));
      if (nextOpen && entry.children == null) {
        void loadDirectoryChildren(entry.path);
      }
    },
    [expandedDirs, loadDirectoryChildren]
  );

  const openFile = useCallback(
    async (targetPath: string, revealLine?: number, forceReload = false) => {
      setSelectedPath(targetPath);
      setActiveTabPath(targetPath);

      const existing = openTabs.find((t) => t.path === targetPath);
      if (existing && !forceReload) {
        if (revealLine !== undefined) {
          setOpenTabs((prev) =>
            prev.map((t) => (t.path === targetPath ? { ...t, revealLine } : t))
          );
        }
        return;
      }

      setOpenTabs((prev) => {
        const placeholder: OpenIdeTab = {
          path: targetPath,
          content: existing?.content ?? "",
          savedContent: existing?.savedContent ?? "",
          mtimeMs: existing?.mtimeMs ?? null,
          size: existing?.size ?? 0,
          isBinary: false,
          languageHint: existing?.languageHint ?? "plaintext",
          loading: true,
          error: null,
          isDirty: false,
          isDiffView: false,
          diffLoading: false,
          diffError: null,
          diffData: null,
          revealLine,
        };
        if (existing) {
          return prev.map((t) => (t.path === targetPath ? placeholder : t));
        }
        return [...prev, placeholder];
      });

      try {
        const res = await fetchWorkspaceFileContent(projectId, targetPath);
        setConflictPath((prev) => (prev === targetPath ? null : prev));
        setSleepingRequired(false);
        setOpenTabs((prev) =>
          prev.map((t) =>
            t.path === targetPath
              ? {
                  ...t,
                  content: res.content ?? "",
                  savedContent: res.content ?? "",
                  mtimeMs: res.mtime_ms,
                  size: res.size,
                  isBinary: res.is_binary,
                  languageHint: res.language_hint,
                  loading: false,
                  error: null,
                  isDirty: false,
                }
              : t
          )
        );
      } catch (err) {
        const msg = handleApiError(err);
        setOpenTabs((prev) =>
          prev.map((t) => (t.path === targetPath ? { ...t, loading: false, error: msg } : t))
        );
      }
    },
    [projectId, openTabs, handleApiError]
  );

  const handleSaveTab = useCallback(
    async (targetPath: string, forceOverwrite = false) => {
      if (readOnly) return;
      const tab = openTabs.find((t) => t.path === targetPath);
      if (!tab || tab.loading || tab.isBinary) return;

      setSaveFeedback("saving");
      try {
        const res = await saveWorkspaceFileContent(projectId, {
          path: tab.path,
          content: tab.content,
          expected_mtime_ms: forceOverwrite ? undefined : tab.mtimeMs,
        });
        setConflictPath((prev) => (prev === targetPath ? null : prev));
        setOpenTabs((prev) =>
          prev.map((t) =>
            t.path === targetPath
              ? {
                  ...t,
                  savedContent: t.content,
                  isDirty: false,
                  mtimeMs: res.mtime_ms,
                  size: res.size,
                  languageHint: res.language_hint,
                }
              : t
          )
        );
        setSaveFeedback("saved");
        if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
        savedTimerRef.current = setTimeout(() => setSaveFeedback("idle"), 1500);
        onFileSaved?.();
        void loadRootTree();
      } catch (err) {
        if (err instanceof WorkspaceFileApiError && err.status === 409 && !err.message.toLowerCase().includes("sleeping")) {
          setConflictPath(targetPath);
        }
        const msg = handleApiError(err);
        setSaveFeedback("error");
        setOpenTabs((prev) =>
          prev.map((t) => (t.path === targetPath ? { ...t, error: err instanceof WorkspaceFileApiError && err.status === 409 ? null : msg } : t))
        );
      }
    },
    [projectId, openTabs, readOnly, onFileSaved, loadRootTree, handleApiError]
  );

  const handleChangeContent = useCallback((targetPath: string, value: string) => {
    setOpenTabs((prev) =>
      prev.map((t) =>
        t.path === targetPath
          ? {
              ...t,
              content: value,
              isDirty: value !== t.savedContent,
            }
          : t
      )
    );
  }, []);

  const handleToggleDiff = useCallback(
    async (targetPath: string) => {
      const tab = openTabs.find((t) => t.path === targetPath);
      if (!tab || tab.isBinary) return;
      if (tab.isDiffView) {
        setOpenTabs((prev) =>
          prev.map((t) => (t.path === targetPath ? { ...t, isDiffView: false } : t))
        );
        return;
      }

      setOpenTabs((prev) =>
        prev.map((t) =>
          t.path === targetPath ? { ...t, isDiffView: true, diffLoading: true, diffError: null } : t
        )
      );
      try {
        const diff = await fetchWorkspaceFileDiff(projectId, targetPath);
        setOpenTabs((prev) =>
          prev.map((t) =>
            t.path === targetPath ? { ...t, diffLoading: false, diffData: diff } : t
          )
        );
      } catch (err) {
        const msg = handleApiError(err);
        setOpenTabs((prev) =>
          prev.map((t) =>
            t.path === targetPath ? { ...t, diffLoading: false, diffError: msg } : t
          )
        );
      }
    },
    [projectId, openTabs, handleApiError]
  );

  const handleCloseTab = useCallback(
    (targetPath: string) => {
      setOpenTabs((prev) => {
        const next = prev.filter((t) => t.path !== targetPath);
        if (activeTabPath === targetPath) {
          const closedIdx = prev.findIndex((t) => t.path === targetPath);
          const fallback = next[Math.min(closedIdx, next.length - 1)] ?? null;
          setActiveTabPath(fallback ? fallback.path : null);
        }
        return next;
      });
      setConflictPath((prev) => (prev === targetPath ? null : prev));
    },
    [activeTabPath]
  );

  const handleCreateEntry = useCallback(
    async (targetPath: string, type: WorkspaceEntryType): Promise<boolean> => {
      try {
        await createWorkspaceEntry(projectId, { path: targetPath, type, content: "" });
        await loadRootTree();
        const slashIdx = targetPath.lastIndexOf("/");
        if (slashIdx > 0) {
          const parent = targetPath.slice(0, slashIdx);
          setExpandedDirs((prev) => ({ ...prev, [parent]: true }));
        }
        if (type === "file") {
          await openFile(targetPath);
        }
        onFileSaved?.();
        return true;
      } catch (err) {
        setTreeError(handleApiError(err));
        return false;
      }
    },
    [projectId, loadRootTree, openFile, onFileSaved, handleApiError]
  );

  const handleRenameEntry = useCallback(
    async (oldPath: string, newPath: string): Promise<boolean> => {
      try {
        await renameWorkspaceEntry(projectId, { old_path: oldPath, new_path: newPath });
        setOpenTabs((prev) =>
          prev.map((t) => {
            if (t.path === oldPath) return { ...t, path: newPath };
            if (t.path.startsWith(`${oldPath}/`)) {
              return { ...t, path: `${newPath}${t.path.slice(oldPath.length)}` };
            }
            return t;
          })
        );
        setActiveTabPath((prev) => {
          if (prev === oldPath) return newPath;
          if (prev && prev.startsWith(`${oldPath}/`)) {
            return `${newPath}${prev.slice(oldPath.length)}`;
          }
          return prev;
        });
        await loadRootTree();
        onFileSaved?.();
        return true;
      } catch (err) {
        setTreeError(handleApiError(err));
        return false;
      }
    },
    [projectId, loadRootTree, onFileSaved, handleApiError]
  );

  const handleDeleteEntry = useCallback(
    async (targetPath: string): Promise<boolean> => {
      try {
        await deleteWorkspaceEntry(projectId, targetPath);
        setOpenTabs((prev) =>
          prev.filter((t) => t.path !== targetPath && !t.path.startsWith(`${targetPath}/`))
        );
        if (
          activeTabPath === targetPath ||
          (activeTabPath && activeTabPath.startsWith(`${targetPath}/`))
        ) {
          setActiveTabPath(null);
        }
        await loadRootTree();
        onFileSaved?.();
        return true;
      } catch (err) {
        setTreeError(handleApiError(err));
        return false;
      }
    },
    [projectId, activeTabPath, loadRootTree, onFileSaved, handleApiError]
  );

  const handleRunSearch = useCallback(
    async (query: string) => {
      const clean = query.trim();
      if (!clean) {
        setSearchMatches([]);
        setSearchTruncated(false);
        return;
      }
      setSearchLoading(true);
      setSearchError(null);
      try {
        const res = await searchWorkspaceFiles(projectId, clean, 100);
        setSearchMatches(res.matches);
        setSearchTruncated(res.truncated);
      } catch (err) {
        setSearchError(handleApiError(err));
      } finally {
        setSearchLoading(false);
      }
    },
    [projectId, handleApiError]
  );

  useEffect(() => {
    const cleanFile = (ideFile || "").trim().replace(/^\/+/, "");
    if (!cleanFile) return;
    if (workspaceStatus === "sleeping" || workspaceStatus === "stopped") return;
    const safeLine =
      typeof ideLine === "number" && Number.isFinite(ideLine) && ideLine > 0
        ? Math.floor(ideLine)
        : undefined;
    const targetKey = `${projectId}:${cleanFile}:${safeLine ?? ""}`;
    if (lastIdeTargetRef.current === targetKey) return;
    lastIdeTargetRef.current = targetKey;
    void openFile(cleanFile, safeLine);
    const slashIdx = cleanFile.lastIndexOf("/");
    if (slashIdx > 0) {
      const parts = cleanFile.slice(0, slashIdx).split("/").filter(Boolean);
      setExpandedDirs((prev) => {
        const next = { ...prev };
        let cur = "";
        for (const part of parts) {
          cur = cur ? `${cur}/${part}` : part;
          next[cur] = true;
        }
        return next;
      });
    }
  }, [projectId, ideFile, ideLine, workspaceStatus, openFile]);

  // Auto-save active dirty tab after 1s idle debounce when enabled
  useEffect(() => {
    if (!autoSave || readOnly || !activeTab || !activeTab.isDirty || activeTab.isBinary) {
      return;
    }
    if (autoSaveTimerRef.current) {
      clearTimeout(autoSaveTimerRef.current);
    }
    autoSaveTimerRef.current = setTimeout(() => {
      void handleSaveTab(activeTab.path);
    }, 1000);
    return () => {
      if (autoSaveTimerRef.current) {
        clearTimeout(autoSaveTimerRef.current);
      }
    };
  }, [autoSave, readOnly, activeTab, handleSaveTab]);

  // Global IDE keyboard shortcuts: Ctrl+S, Ctrl+P, Ctrl+Shift+F
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      const key = e.key.toLowerCase();
      if (key === "s" && !e.shiftKey) {
        if (activeTab && !readOnly) {
          e.preventDefault();
          void handleSaveTab(activeTab.path);
        }
      } else if (key === "p" && !e.shiftKey) {
        e.preventDefault();
        setQuickOpenVisible(true);
      } else if (key === "f" && e.shiftKey) {
        e.preventDefault();
        setSidebarOpen(true);
        setSidebarTab("search");
        setTimeout(() => searchInputRef.current?.focus(), 0);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeTab, readOnly, handleSaveTab]);

  useEffect(() => {
    return () => {
      if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
      if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
    };
  }, []);

  // Re-expand previously opened directory when root refreshes
  useEffect(() => {
    const openNeedLoad = Object.entries(expandedDirs)
      .filter(([, open]) => open)
      .map(([p]) => p)
      .filter((p) => {
        const ent = findEntry(treeEntries, p);
        return ent && ent.children == null && !loadingDirs[p];
      });
    if (openNeedLoad.length > 0) {
      for (const dirPath of openNeedLoad.slice(0, 3)) {
        void loadDirectoryChildren(dirPath);
      }
    }
  }, [treeEntries, expandedDirs, loadingDirs, loadDirectoryChildren]);

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-[#FFFFFF] text-[#111827]">
      {readOnly && (
        <div className="flex h-7 shrink-0 items-center gap-1.5 border-b border-[#E5E7EB] bg-[#F8FAFC] px-3 text-[11px] text-[#64748B]">
          <Lock className="h-3 w-3 text-[#0891B2]" />
          <span>Read-only preview — Save as Persistent Project to edit</span>
        </div>
      )}

      {(sleepingRequired || (workspaceStatus && workspaceStatus !== "running")) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#A5F3FC] bg-[#ECFEFF] px-3 py-1.5 text-xs text-[#0E7490]">
          <span>
            Workspace is currently {workspaceStatus || "sleeping"}. Wake the container to browse and edit{" "}
            <code className="font-mono">/workspace</code>.
          </span>
          {onWakeProject && (
            <button
              type="button"
              disabled={isWakingProject}
              onClick={() => void onWakeProject()}
              className="inline-flex h-7 items-center gap-1.5 rounded-md bg-[#0891B2] px-2.5 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490] disabled:opacity-50"
            >
              <Play className="h-3 w-3" />
              <span>{isWakingProject ? "Waking..." : "Wake Workspace"}</span>
            </button>
          )}
        </div>
      )}

      <div className="flex min-h-0 flex-1 overflow-hidden">
        {sidebarOpen && (
          <FileExplorer
            entries={treeEntries}
            loading={treeLoading}
            error={treeError}
            expandedDirs={expandedDirs}
            loadingDirs={loadingDirs}
            selectedPath={selectedPath}
            activeTabPath={activeTabPath}
            sidebarTab={sidebarTab}
            readOnly={readOnly}
            searchQuery={searchQuery}
            searchMatches={searchMatches}
            searchLoading={searchLoading}
            searchTruncated={searchTruncated}
            searchError={searchError}
            onSidebarTabChange={setSidebarTab}
            onSearchQueryChange={setSearchQuery}
            onRunSearch={(q) => void handleRunSearch(q)}
            onRefreshTree={() => void loadRootTree()}
            onToggleDir={handleToggleDir}
            onSelectFile={(p, line) => void openFile(p, line)}
            onCreateEntry={handleCreateEntry}
            onRenameEntry={handleRenameEntry}
            onDeleteEntry={handleDeleteEntry}
            onCollapse={() => setSidebarOpen(false)}
            searchInputRef={searchInputRef}
          />
        )}

        <CodeEditorPane
          tabs={openTabs}
          activeTab={activeTab}
          readOnly={readOnly}
          sidebarOpen={sidebarOpen}
          autoSave={autoSave}
          wordWrap={wordWrap}
          saveFeedback={saveFeedback}
          conflictPath={conflictPath}
          onShowSidebar={() => setSidebarOpen(true)}
          onSelectTab={(p) => setActiveTabPath(p)}
          onCloseTab={handleCloseTab}
          onChangeContent={handleChangeContent}
          onSaveTab={handleSaveTab}
          onReloadTab={(p) => openFile(p, undefined, true)}
          onToggleDiff={handleToggleDiff}
          onToggleAutoSave={() => setAutoSave((v) => !v)}
          onToggleWordWrap={() => setWordWrap((v) => !v)}
          onOpenQuickOpen={() => setQuickOpenVisible(true)}
          onOpenSearch={() => {
            setSidebarOpen(true);
            setSidebarTab("search");
            setTimeout(() => searchInputRef.current?.focus(), 0);
          }}
        />
      </div>

      {quickOpenVisible && (
        <QuickOpenModal
          projectId={projectId}
          entries={treeEntries}
          onSelectFile={(p) => void openFile(p)}
          onClose={() => setQuickOpenVisible(false)}
        />
      )}
    </div>
  );
}
