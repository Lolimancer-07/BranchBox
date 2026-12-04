"use client";

import { useEffect, useRef, useState } from "react";
import { Columns2, Rows2 } from "lucide-react";
import { BranchPreviewPane } from "./BranchPreviewPane";
import { BranchInstance } from "./types";

interface SplitPreviewWorkspaceProps {
  instances: BranchInstance[];
  latestLogsByBranch?: Record<string, string>;
  onRestartBranch: (branchSlug: string) => Promise<void>;
  onOpenTerminal?: (instanceId: string, branchName: string) => void;
  onRetryWithOverrides?: (instance: BranchInstance) => void;
}

export function SplitPreviewWorkspace({
  instances,
  latestLogsByBranch,
  onRestartBranch,
  onOpenTerminal,
  onRetryWithOverrides,
}: SplitPreviewWorkspaceProps) {
  const [orientation, setOrientation] = useState<"horizontal" | "vertical">("horizontal");
  const [splitPercent, setSplitPercent] = useState(50);
  const [isDragging, setIsDragging] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!isDragging) return;

    const handleMouseMove = (e: MouseEvent) => {
      if (!containerRef.current) return;
      const rect = containerRef.current.getBoundingClientRect();
      if (orientation === "horizontal") {
        const pct = ((e.clientX - rect.left) / Math.max(rect.width, 1)) * 100;
        setSplitPercent(Math.min(82, Math.max(18, pct)));
      } else {
        const pct = ((e.clientY - rect.top) / Math.max(rect.height, 1)) * 100;
        setSplitPercent(Math.min(82, Math.max(18, pct)));
      }
    };

    const handleMouseUp = () => {
      setIsDragging(false);
    };

    window.addEventListener("mousemove", handleMouseMove);
    window.addEventListener("mouseup", handleMouseUp);
    window.addEventListener("blur", handleMouseUp);
    return () => {
      window.removeEventListener("mousemove", handleMouseMove);
      window.removeEventListener("mouseup", handleMouseUp);
      window.removeEventListener("blur", handleMouseUp);
    };
  }, [isDragging, orientation]);

  const roleForIndex = (idx: number) => {
    if (instances.length === 1) return undefined;
    if (idx === 0) return "BASE";
    if (idx === 1) return "COMPARE";
    return `BRANCH ${idx + 1}`;
  };

  if (instances.length === 0) {
    return (
      <div className="flex flex-1 items-center justify-center bg-[#F4F4F5] text-xs text-[#52525B]">
        No branch instances in this session.
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-[#F4F4F5]">
      {instances.length >= 2 && (
        <div className="flex items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1 text-[11px] text-[#52525B]">
          <div className="flex items-center gap-2 font-mono text-[10.5px]">
            <span>Isolated Live Viewports ({instances.length})</span>
            <span className="text-[#E4E4E7]">|</span>
            <span>Drag divider to resize · Double-click to reset</span>
          </div>
          <div className="inline-flex items-center rounded border border-[#E4E4E7] bg-[#FFFFFF] p-0.5">
            <button
              type="button"
              onClick={() => setOrientation("horizontal")}
              className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10.5px] font-medium transition-colors ${
                orientation === "horizontal"
                  ? "bg-[#0891B2] text-[#FFFFFF]"
                  : "text-[#52525B] hover:text-[#18181B]"
              }`}
            >
              <Columns2 className="h-3 w-3" />
              Side-by-Side
            </button>
            <button
              type="button"
              onClick={() => setOrientation("vertical")}
              className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10.5px] font-medium transition-colors ${
                orientation === "vertical"
                  ? "bg-[#0891B2] text-[#FFFFFF]"
                  : "text-[#52525B] hover:text-[#18181B]"
              }`}
            >
              <Rows2 className="h-3 w-3" />
              Stacked
            </button>
          </div>
        </div>
      )}

      <div
        ref={containerRef}
        className={`flex min-h-0 flex-1 ${
          orientation === "horizontal" ? "flex-row" : "flex-col"
        }`}
      >
        {isDragging && (
          <div
            className={`fixed inset-0 z-50 select-none ${
              orientation === "horizontal" ? "cursor-col-resize" : "cursor-row-resize"
            }`}
          />
        )}
        {instances.length === 1 ? (
          <BranchPreviewPane
            instance={instances[0]}
            roleLabel={roleForIndex(0)}
            isDraggingDivider={isDragging}
            latestLog={latestLogsByBranch?.[instances[0].branch_name]}
            onRestartBranch={onRestartBranch}
            onOpenTerminal={onOpenTerminal}
            onRetryWithOverrides={onRetryWithOverrides}
          />
        ) : instances.length === 2 ? (
          <>
            <div
              style={{
                flexBasis: `${splitPercent}%`,
                flexGrow: 0,
                flexShrink: 0,
              }}
              className="flex min-h-0 min-w-0 flex-col"
            >
              <BranchPreviewPane
                instance={instances[0]}
                roleLabel={roleForIndex(0)}
                isDraggingDivider={isDragging}
                latestLog={latestLogsByBranch?.[instances[0].branch_name]}
                onRestartBranch={onRestartBranch}
                onOpenTerminal={onOpenTerminal}
                onRetryWithOverrides={onRetryWithOverrides}
              />
            </div>

            <div
              role="separator"
              aria-orientation={orientation === "horizontal" ? "vertical" : "horizontal"}
              onMouseDown={(e) => {
                e.preventDefault();
                setIsDragging(true);
              }}
              onDoubleClick={() => setSplitPercent(50)}
              title="Drag to resize · Double-click to reset 50/50"
              className={`group flex shrink-0 items-center justify-center bg-[#E4E4E7] transition-colors hover:bg-[#0891B2] ${
                orientation === "horizontal"
                  ? "w-1.5 cursor-col-resize"
                  : "h-1.5 cursor-row-resize"
              } ${isDragging ? "bg-[#0891B2]" : ""}`}
            >
              <span
                className={`rounded-full transition-colors ${
                  orientation === "horizontal" ? "h-8 w-0.5" : "h-0.5 w-8"
                } ${
                  isDragging ? "bg-[#FFFFFF]" : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
                }`}
              />
            </div>

            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <BranchPreviewPane
                instance={instances[1]}
                roleLabel={roleForIndex(1)}
                isDraggingDivider={isDragging}
                latestLog={latestLogsByBranch?.[instances[1].branch_name]}
                onRestartBranch={onRestartBranch}
                onOpenTerminal={onOpenTerminal}
                onRetryWithOverrides={onRetryWithOverrides}
              />
            </div>
          </>
        ) : (
          // 3-branch split: resizable first pane vs equal remainder for 2nd & 3rd
          <>
            <div
              style={{
                flexBasis: `${Math.min(Math.max(splitPercent, 25), 55)}%`,
                flexGrow: 0,
                flexShrink: 0,
              }}
              className="flex min-h-0 min-w-0 flex-col"
            >
              <BranchPreviewPane
                instance={instances[0]}
                roleLabel={roleForIndex(0)}
                isDraggingDivider={isDragging}
                latestLog={latestLogsByBranch?.[instances[0].branch_name]}
                onRestartBranch={onRestartBranch}
                onOpenTerminal={onOpenTerminal}
                onRetryWithOverrides={onRetryWithOverrides}
              />
            </div>

            <div
              role="separator"
              aria-orientation={orientation === "horizontal" ? "vertical" : "horizontal"}
              onMouseDown={(e) => {
                e.preventDefault();
                setIsDragging(true);
              }}
              onDoubleClick={() => setSplitPercent(34)}
              title="Drag to resize · Double-click to reset"
              className={`group flex shrink-0 items-center justify-center bg-[#E4E4E7] transition-colors hover:bg-[#0891B2] ${
                orientation === "horizontal"
                  ? "w-1.5 cursor-col-resize"
                  : "h-1.5 cursor-row-resize"
              } ${isDragging ? "bg-[#0891B2]" : ""}`}
            >
              <span
                className={`rounded-full transition-colors ${
                  orientation === "horizontal" ? "h-8 w-0.5" : "h-0.5 w-8"
                } ${
                  isDragging ? "bg-[#FFFFFF]" : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
                }`}
              />
            </div>

            <div
              className={`flex min-h-0 min-w-0 flex-1 ${
                orientation === "horizontal" ? "flex-row" : "flex-col"
              }`}
            >
              {instances.slice(1).map((inst, subIdx) => (
                <div
                  key={inst.instance_id}
                  className={`flex min-h-0 min-w-0 flex-1 flex-col ${
                    subIdx > 0
                      ? orientation === "horizontal"
                        ? "border-l border-[#E4E4E7]"
                        : "border-t border-[#E4E4E7]"
                      : ""
                  }`}
                >
                  <BranchPreviewPane
                    instance={inst}
                    roleLabel={roleForIndex(subIdx + 1)}
                    isDraggingDivider={isDragging}
                    latestLog={latestLogsByBranch?.[inst.branch_name]}
                    onRestartBranch={onRestartBranch}
                    onOpenTerminal={onOpenTerminal}
                    onRetryWithOverrides={onRetryWithOverrides}
                  />
                </div>
              ))}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
