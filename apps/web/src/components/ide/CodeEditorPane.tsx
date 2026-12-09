"use client";

import dynamic from "next/dynamic";
import { useEffect, useRef, useState } from "react";
import type { Monaco } from "@monaco-editor/react";
import type { editor as MonacoEditorNS } from "monaco-editor";
import {
  Check,
  Code2,
  FileDiff,
  PanelLeftOpen,
  RotateCw,
  Save,
  Search,
  WrapText,
  X,
} from "lucide-react";
import {
  BRANCHBOX_MONACO_THEME,
  defineBranchBoxMonacoTheme,
  ensureMonacoConfigured,
} from "../../lib/monaco-setup";
import type { OpenIdeTab } from "./types";

function EditorSkeleton() {
  return (
    <div className="flex h-full flex-col gap-2 bg-[#FFFFFF] p-4">
      <div className="h-3 w-48 animate-pulse rounded bg-[#F1F5F9]" />
      <div className="h-3 w-80 animate-pulse rounded bg-[#F8FAFC]" />
      <div className="h-3 w-64 animate-pulse rounded bg-[#F1F5F9]" />
      <div className="h-3 w-72 animate-pulse rounded bg-[#F8FAFC]" />
    </div>
  );
}

const MonacoEditor = dynamic(
  () => {
    ensureMonacoConfigured();
    return import("@monaco-editor/react").then((mod) => mod.default);
  },
  {
    ssr: false,
    loading: () => <EditorSkeleton />,
  }
);

const MonacoDiffEditor = dynamic(
  () => {
    ensureMonacoConfigured();
    return import("@monaco-editor/react").then((mod) => mod.DiffEditor);
  },
  {
    ssr: false,
    loading: () => <EditorSkeleton />,
  }
);

interface CodeEditorPaneProps {
  tabs: OpenIdeTab[];
  activeTab: OpenIdeTab | null;
  readOnly?: boolean;
  sidebarOpen: boolean;
  autoSave: boolean;
  wordWrap: boolean;
  saveFeedback: "idle" | "saving" | "saved" | "error";
  conflictPath: string | null;
  onShowSidebar: () => void;
  onSelectTab: (path: string) => void;
  onCloseTab: (path: string) => void;
  onChangeContent: (path: string, value: string) => void;
  onSaveTab: (path: string, forceOverwrite?: boolean) => Promise<void>;
  onReloadTab: (path: string) => Promise<void>;
  onToggleDiff: (path: string) => Promise<void>;
  onToggleAutoSave: () => void;
  onToggleWordWrap: () => void;
  onOpenQuickOpen: () => void;
  onOpenSearch: () => void;
}

function getBasename(relPath: string): string {
  const idx = relPath.lastIndexOf("/");
  return idx >= 0 ? relPath.slice(idx + 1) : relPath;
}

function formatByteSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function CodeEditorPane({
  tabs,
  activeTab,
  readOnly = false,
  sidebarOpen,
  autoSave,
  wordWrap,
  saveFeedback,
  conflictPath,
  onShowSidebar,
  onSelectTab,
  onCloseTab,
  onChangeContent,
  onSaveTab,
  onReloadTab,
  onToggleDiff,
  onToggleAutoSave,
  onToggleWordWrap,
  onOpenQuickOpen,
  onOpenSearch,
}: CodeEditorPaneProps) {
  const [cursorPos, setCursorPos] = useState<{ line: number; col: number }>({ line: 1, col: 1 });
  const editorRef = useRef<MonacoEditorNS.IStandaloneCodeEditor | null>(null);
  const saveActionRef = useRef<() => void>(() => {});

  useEffect(() => {
    saveActionRef.current = () => {
      if (activeTab && !readOnly) {
        void onSaveTab(activeTab.path);
      }
    };
  }, [activeTab, readOnly, onSaveTab]);

  useEffect(() => {
    const ed = editorRef.current;
    if (!ed || !activeTab?.revealLine) return;
    const line = Math.max(1, activeTab.revealLine);
    ed.revealLineInCenter(line);
    ed.setPosition({ lineNumber: line, column: 1 });
    ed.focus();
  }, [activeTab?.path, activeTab?.revealLine]);

  const handleBeforeMount = (monaco: Monaco) => {
    ensureMonacoConfigured();
    defineBranchBoxMonacoTheme(monaco);
  };

  const handleEditorMount = (
    editor: MonacoEditorNS.IStandaloneCodeEditor,
    monaco: Monaco
  ) => {
    editorRef.current = editor;
    if (monaco?.KeyMod && monaco?.KeyCode) {
      editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => {
        saveActionRef.current();
      });
    }
    editor.onDidChangeCursorPosition((ev) => {
      setCursorPos({
        line: ev.position.lineNumber,
        col: ev.position.column,
      });
    });
    if (activeTab?.revealLine) {
      editor.revealLineInCenter(activeTab.revealLine);
      editor.setPosition({ lineNumber: activeTab.revealLine, column: 1 });
    }
  };

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col bg-[#FFFFFF]">
      {/* Tab Bar & Editor Actions */}
      <div className="flex h-9 shrink-0 items-center justify-between border-b border-[#E5E7EB] bg-[#F8FAFC]">
        <div className="flex h-full min-w-0 flex-1 items-center overflow-x-auto">
          {!sidebarOpen && (
            <button
              type="button"
              onClick={onShowSidebar}
              aria-label="Show file explorer"
              title="Show Explorer"
              className="inline-flex h-full shrink-0 items-center border-r border-[#E5E7EB] px-2.5 text-[#64748B] hover:bg-[#FFFFFF] hover:text-[#111827]"
            >
              <PanelLeftOpen className="h-3.5 w-3.5" />
            </button>
          )}

          {tabs.map((tab) => {
            const isActive = activeTab?.path === tab.path;
            return (
              <div
                key={tab.path}
                className={`group flex h-full max-w-[200px] shrink-0 items-center border-r border-[#E5E7EB] ${
                  isActive
                    ? "border-t-2 border-t-[#0891B2] bg-[#FFFFFF] text-[#111827]"
                    : "bg-[#F8FAFC] text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
                }`}
                onMouseDown={(e) => {
                  if (e.button === 1) {
                    e.preventDefault();
                    onCloseTab(tab.path);
                  }
                }}
              >
                <button
                  type="button"
                  onClick={() => onSelectTab(tab.path)}
                  title={tab.path}
                  className="flex h-full min-w-0 flex-1 items-center gap-1.5 pl-2.5 pr-1 font-mono text-[11.5px]"
                >
                  <span className="truncate">{getBasename(tab.path)}</span>
                  {tab.isDirty && (
                    <span
                      aria-label={`Unsaved changes in ${tab.path}`}
                      className="text-[10px] leading-none text-[#0891B2]"
                    >
                      ●
                    </span>
                  )}
                </button>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    onCloseTab(tab.path);
                  }}
                  aria-label={`Close ${tab.path}`}
                  className="mr-1 inline-flex h-4 w-4 shrink-0 items-center justify-center rounded text-[#94A3B8] opacity-75 hover:bg-[#E5E7EB] hover:text-[#111827] group-hover:opacity-100"
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
            );
          })}
        </div>

        {/* Editor Controls */}
        <div className="flex shrink-0 items-center gap-1 border-l border-[#E5E7EB] bg-[#F8FAFC] px-2">
          {saveFeedback === "saved" && (
            <span className="inline-flex items-center gap-1 rounded bg-[#ECFEFF] px-1.5 py-0.5 text-[10.5px] font-medium text-[#0E7490]">
              <Check className="h-3 w-3" />
              Saved
            </span>
          )}
          {saveFeedback === "saving" && (
            <span className="font-mono text-[10.5px] text-[#64748B]">Saving...</span>
          )}

          {activeTab && !readOnly && (
            <button
              type="button"
              onClick={() => void onSaveTab(activeTab.path)}
              disabled={!activeTab.isDirty || activeTab.isBinary || activeTab.loading}
              aria-label="Save file"
              title="Save (Ctrl+S)"
              className="inline-flex h-6 items-center gap-1 rounded border border-[#E5E7EB] bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] disabled:cursor-not-allowed disabled:opacity-45"
            >
              <Save className="h-3 w-3" />
              <span className="hidden sm:inline">Save</span>
            </button>
          )}

          {!readOnly && (
            <button
              type="button"
              onClick={onToggleAutoSave}
              aria-pressed={autoSave}
              aria-label="Toggle auto-save"
              title="Auto-save changes after 1 second"
              className={`inline-flex h-6 items-center rounded border px-2 text-[10.5px] font-medium transition-colors ${
                autoSave
                  ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                  : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] hover:text-[#111827]"
              }`}
            >
              Auto
            </button>
          )}

          {activeTab && !activeTab.isBinary && (
            <button
              type="button"
              onClick={() => void onToggleDiff(activeTab.path)}
              aria-pressed={activeTab.isDiffView}
              aria-label="Toggle Git diff"
              title="Compare against HEAD"
              className={`inline-flex h-6 items-center gap-1 rounded border px-2 text-[11px] font-medium transition-colors ${
                activeTab.isDiffView
                  ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                  : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <FileDiff className="h-3 w-3" />
              <span className="hidden sm:inline">Diff</span>
            </button>
          )}

          <button
            type="button"
            onClick={onToggleWordWrap}
            aria-pressed={wordWrap}
            aria-label="Toggle word wrap"
            title="Toggle Word Wrap"
            className={`inline-flex h-6 w-6 items-center justify-center rounded border transition-colors ${
              wordWrap
                ? "border-[#0891B2] bg-[#ECFEFF] text-[#0E7490]"
                : "border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] hover:text-[#111827]"
            }`}
          >
            <WrapText className="h-3.5 w-3.5" />
          </button>

          <button
            type="button"
            onClick={onOpenQuickOpen}
            aria-label="Quick open file"
            title="Quick Open (Ctrl+P)"
            className="inline-flex h-6 w-6 items-center justify-center rounded border border-[#E5E7EB] bg-[#FFFFFF] text-[#64748B] hover:text-[#111827]"
          >
            <Search className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* Conflict Alert Bar */}
      {activeTab && conflictPath === activeTab.path && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-[#F59E0B]/40 bg-[#FFFBEB] px-3 py-1.5 text-[11.5px] text-[#92400E]"
        >
          <span>
            <code className="font-mono">{activeTab.path}</code> changed externally on disk.
          </span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => void onReloadTab(activeTab.path)}
              className="inline-flex h-6 items-center gap-1 rounded border border-[#D97706]/40 bg-[#FFFFFF] px-2 text-[11px] font-medium text-[#92400E] hover:bg-[#FEF3C7]"
            >
              <RotateCw className="h-3 w-3" />
              Reload from Disk
            </button>
            <button
              type="button"
              onClick={() => void onSaveTab(activeTab.path, true)}
              className="inline-flex h-6 items-center rounded bg-[#0891B2] px-2 text-[11px] font-medium text-[#FFFFFF] hover:bg-[#0E7490]"
            >
              Overwrite Disk
            </button>
          </div>
        </div>
      )}

      {/* Editor Canvas */}
      <div className="relative min-h-0 flex-1 bg-[#FFFFFF]">
        {!activeTab ? (
          <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center">
            <div className="flex h-10 w-10 items-center justify-center rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] text-[#0891B2]">
              <Code2 className="h-5 w-5" />
            </div>
            <div>
              <p className="text-xs font-medium text-[#111827]">
                Select a file from the explorer to start editing
              </p>
              <p className="mt-1 text-[11.5px] text-[#64748B]">
                Saves write directly to <code className="font-mono text-[#111827]">/workspace</code>{" "}
                for instant live-preview HMR.
              </p>
            </div>
            <div className="flex flex-wrap items-center justify-center gap-2 pt-1 text-[11px] text-[#64748B]">
              <button
                type="button"
                onClick={onOpenQuickOpen}
                className="inline-flex items-center gap-1.5 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-2.5 py-1 hover:border-[#0891B2] hover:text-[#111827]"
              >
                <span className="font-mono text-[10.5px]">Ctrl+P</span>
                <span>Quick Open</span>
              </button>
              <button
                type="button"
                onClick={onOpenSearch}
                className="inline-flex items-center gap-1.5 rounded border border-[#E5E7EB] bg-[#F8FAFC] px-2.5 py-1 hover:border-[#0891B2] hover:text-[#111827]"
              >
                <span className="font-mono text-[10.5px]">Ctrl+Shift+F</span>
                <span>Search Files</span>
              </button>
            </div>
          </div>
        ) : activeTab.loading ? (
          <EditorSkeleton />
        ) : activeTab.error ? (
          <div className="flex h-full items-center justify-center p-6">
            <div className="max-w-md rounded-md border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-xs text-[#B91C1C]">
              {activeTab.error}
            </div>
          </div>
        ) : activeTab.isBinary ? (
          <div className="flex h-full items-center justify-center p-6">
            <div className="rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] px-6 py-5 text-center">
              <div className="font-mono text-xs font-medium text-[#111827]">
                Binary file preview unavailable in editor
              </div>
              <div className="mt-1 font-mono text-[11px] text-[#64748B]">
                {activeTab.path} · {formatByteSize(activeTab.size)}
              </div>
            </div>
          </div>
        ) : activeTab.isDiffView ? (
          activeTab.diffLoading ? (
            <EditorSkeleton />
          ) : activeTab.diffError ? (
            <div className="flex h-full items-center justify-center p-6">
              <div className="rounded-md border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-xs text-[#B91C1C]">
                {activeTab.diffError}
              </div>
            </div>
          ) : (
            <MonacoDiffEditor
              key={`diff:${activeTab.path}`}
              height="100%"
              language={activeTab.languageHint}
              original={activeTab.diffData?.original_content ?? ""}
              modified={activeTab.content}
              theme={BRANCHBOX_MONACO_THEME}
              beforeMount={handleBeforeMount}
              keepCurrentOriginalModel={true}
              keepCurrentModifiedModel={true}
              options={{
                readOnly: true,
                renderSideBySide: true,
                minimap: { enabled: false },
                scrollBeyondLastLine: false,
                fontSize: 13,
                wordWrap: wordWrap ? "on" : "off",
                automaticLayout: true,
              }}
            />
          )
        ) : (
          <MonacoEditor
            path={activeTab.path}
            height="100%"
            language={activeTab.languageHint}
            value={activeTab.content}
            theme={BRANCHBOX_MONACO_THEME}
            beforeMount={handleBeforeMount}
            onMount={handleEditorMount}
            onChange={(val) => onChangeContent(activeTab.path, val ?? "")}
            options={{
              readOnly,
              minimap: { enabled: false },
              fontSize: 13,
              fontFamily: "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace",
              tabSize: 2,
              wordWrap: wordWrap ? "on" : "off",
              scrollBeyondLastLine: false,
              automaticLayout: true,
              renderLineHighlight: "line",
              smoothScrolling: true,
            }}
          />
        )}
      </div>

      {/* Slim Status Footer */}
      <div className="flex h-6 shrink-0 items-center justify-between border-t border-[#E5E7EB] bg-[#F8FAFC] px-3 font-mono text-[10.5px] text-[#64748B]">
        <span className="min-w-0 truncate">
          {activeTab ? activeTab.path : "No file selected"}
          {activeTab?.isDiffView ? " (HEAD vs Working)" : ""}
        </span>
        {activeTab && (
          <div className="flex shrink-0 items-center gap-3 tabular-nums">
            <span>{activeTab.languageHint}</span>
            {!activeTab.isBinary && !activeTab.isDiffView && (
              <span>
                Ln {cursorPos.line}, Col {cursorPos.col}
              </span>
            )}
            <span>{formatByteSize(activeTab.size)}</span>
            <span>UTF-8</span>
          </div>
        )}
      </div>
    </div>
  );
}
