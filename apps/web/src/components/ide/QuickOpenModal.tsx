"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { FileCode2, Search, X } from "lucide-react";
import { searchWorkspaceFiles } from "../../lib/workspace-files-client";
import type { WorkspaceFileEntry } from "../types";

interface QuickOpenModalProps {
  projectId: string;
  entries: WorkspaceFileEntry[];
  onSelectFile: (path: string) => void;
  onClose: () => void;
}

function flattenFiles(entries: WorkspaceFileEntry[]): string[] {
  const out: string[] = [];
  const walk = (list: WorkspaceFileEntry[]) => {
    for (const item of list) {
      if (item.type === "file") {
        out.push(item.path);
      } else if (item.children) {
        walk(item.children);
      }
    }
  };
  walk(entries);
  return out;
}

function fuzzyScore(candidate: string, query: string): number {
  const q = query.trim().toLowerCase();
  if (!q) return 1;
  const c = candidate.toLowerCase();
  const idx = c.indexOf(q);
  if (idx !== -1) {
    return 100 - idx + (c.endsWith(q) ? 20 : 0);
  }
  let qi = 0;
  for (let i = 0; i < c.length && qi < q.length; i++) {
    if (c[i] === q[qi]) qi++;
  }
  return qi === q.length ? 10 : -1;
}

export function QuickOpenModal({
  projectId,
  entries,
  onSelectFile,
  onClose,
}: QuickOpenModalProps) {
  const [query, setQuery] = useState("");
  const [remoteResult, setRemoteResult] = useState<{ query: string; paths: string[] }>({
    query: "",
    paths: [],
  });
  const [selectedIndex, setSelectedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  useEffect(() => {
    const clean = query.trim();
    if (clean.length < 2) {
      return;
    }
    let active = true;
    const timer = setTimeout(() => {
      void searchWorkspaceFiles(projectId, clean, 40)
        .then((res) => {
          if (!active) return;
          const unique = Array.from(
            new Set(
              res.matches
                .filter((m) => m.match_type === "filename")
                .map((m) => m.path)
            )
          );
          setRemoteResult({ query: clean, paths: unique });
        })
        .catch(() => {
          // Fallback cleanly to loaded tree entries
        });
    }, 180);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [projectId, query]);

  const localPaths = useMemo(() => flattenFiles(entries), [entries]);
  const cleanQuery = query.trim();
  const remotePaths = useMemo(
    () => (cleanQuery.length >= 2 && remoteResult.query === cleanQuery ? remoteResult.paths : []),
    [cleanQuery, remoteResult]
  );

  const results = useMemo(() => {
    const combined = Array.from(new Set([...localPaths, ...remotePaths]));
    if (!cleanQuery) {
      return combined.slice(0, 40);
    }
    return combined
      .map((p) => ({ path: p, score: fuzzyScore(p, cleanQuery) }))
      .filter((x) => x.score > 0)
      .sort((a, b) => b.score - a.score || a.path.localeCompare(b.path))
      .slice(0, 40)
      .map((x) => x.path);
  }, [localPaths, remotePaths, cleanQuery]);

  const commitSelection = (targetPath?: string) => {
    const chosen = targetPath ?? results[selectedIndex];
    if (!chosen) return;
    onSelectFile(chosen);
    onClose();
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Quick Open File"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      className="fixed inset-0 z-50 flex items-start justify-center bg-[#111827]/25 px-4 pt-16"
    >
      <div className="w-full max-w-lg overflow-hidden rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] shadow-sm">
        <div className="flex items-center gap-2 border-b border-[#E5E7EB] px-3 py-2">
          <Search className="h-4 w-4 shrink-0 text-[#64748B]" />
          <input
            ref={inputRef}
            type="text"
            aria-label="Quick open filename"
            placeholder="Type file path to open..."
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelectedIndex(0);
            }}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                onClose();
              } else if (e.key === "ArrowDown") {
                e.preventDefault();
                setSelectedIndex((prev) =>
                  results.length === 0 ? 0 : Math.min(results.length - 1, prev + 1)
                );
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setSelectedIndex((prev) => Math.max(0, prev - 1));
              } else if (e.key === "Enter") {
                e.preventDefault();
                commitSelection();
              }
            }}
            className="h-7 min-w-0 flex-1 bg-transparent font-mono text-xs text-[#111827] placeholder-[#94A3B8] focus:outline-none"
          />
          <button
            type="button"
            onClick={onClose}
            aria-label="Close quick open"
            className="rounded p-1 text-[#64748B] hover:bg-[#F1F5F9] hover:text-[#111827]"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>

        <div className="max-h-72 overflow-y-auto py-1">
          {results.length === 0 ? (
            <div className="px-4 py-6 text-center text-xs text-[#64748B]">
              No matching files found.
            </div>
          ) : (
            results.map((filePath, idx) => (
              <button
                key={filePath}
                type="button"
                onClick={() => commitSelection(filePath)}
                className={`flex w-full items-center gap-2 px-3 py-1.5 text-left font-mono text-xs transition-colors ${
                  idx === selectedIndex
                    ? "bg-[#ECFEFF] text-[#0E7490]"
                    : "text-[#111827] hover:bg-[#F8FAFC]"
                }`}
              >
                <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#64748B]" />
                <span className="min-w-0 truncate">{filePath}</span>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
