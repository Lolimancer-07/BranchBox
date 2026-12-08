"use client";

import { useEffect, useRef, useState } from "react";
import { ViewportMode } from "../lib/workspace-format";
import { BranchPreviewPane } from "./BranchPreviewPane";
import { BranchInstance } from "./types";

interface SplitPreviewWorkspaceProps {
  instances: BranchInstance[];
  latestLogsByBranch?: Record<string, string>;
  onRetryWithOverrides?: (instance: BranchInstance) => void;
  viewport?: ViewportMode;
  customWidthPx?: number;
  onViewportChange?: (mode: ViewportMode) => void;
  onCustomWidthChange?: (widthPx: number) => void;
  reloadNonceByBranch?: Record<string, number>;
  orientation?: "horizontal" | "vertical";
  splitPercent?: number;
  onSplitPercentChange?: (percent: number) => void;
}

export function SplitPreviewWorkspace({
  instances,
  latestLogsByBranch,
  onRetryWithOverrides,
  viewport,
  customWidthPx,
  onViewportChange,
  onCustomWidthChange,
  reloadNonceByBranch,
  orientation = "horizontal",
  splitPercent: controlledSplitPercent,
  onSplitPercentChange,
}: SplitPreviewWorkspaceProps) {
  const [internalSplitPercent, setInternalSplitPercent] = useState(50);
  const [isDragging, setIsDragging] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);

  const splitPercent = controlledSplitPercent ?? internalSplitPercent;
  const setSplitPercent = onSplitPercentChange ?? setInternalSplitPercent;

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
  }, [isDragging, orientation, setSplitPercent]);

  if (instances.length === 0) {
    return (
      <div className="flex flex-1 items-center justify-center bg-[#F8FAFC] text-xs text-[#64748B]">
        No branch instances in this session.
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-[#F8FAFC]">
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
            isDraggingDivider={isDragging}
            latestLog={latestLogsByBranch?.[instances[0].branch_name]}
            onRetryWithOverrides={onRetryWithOverrides}
            viewport={viewport}
            customWidthPx={customWidthPx}
            onViewportChange={onViewportChange}
            onCustomWidthChange={onCustomWidthChange}
            reloadNonce={reloadNonceByBranch?.[instances[0].branch_slug] ?? 0}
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
                isDraggingDivider={isDragging}
                latestLog={latestLogsByBranch?.[instances[0].branch_name]}
                onRetryWithOverrides={onRetryWithOverrides}
                viewport={viewport}
                customWidthPx={customWidthPx}
                onViewportChange={onViewportChange}
                onCustomWidthChange={onCustomWidthChange}
                reloadNonce={reloadNonceByBranch?.[instances[0].branch_slug] ?? 0}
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
              className={`group flex shrink-0 items-center justify-center bg-[#E5E7EB] transition-colors hover:bg-[#0891B2] ${
                orientation === "horizontal"
                  ? "w-1.5 cursor-col-resize"
                  : "h-1.5 cursor-row-resize"
              } ${isDragging ? "bg-[#0891B2]" : ""}`}
            >
              <span
                className={`rounded-full transition-colors ${
                  orientation === "horizontal" ? "h-8 w-0.5" : "h-0.5 w-8"
                } ${
                  isDragging ? "bg-[#FFFFFF]" : "bg-[#64748B]/40 group-hover:bg-[#FFFFFF]"
                }`}
              />
            </div>

            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <BranchPreviewPane
                instance={instances[1]}
                isDraggingDivider={isDragging}
                latestLog={latestLogsByBranch?.[instances[1].branch_name]}
                onRetryWithOverrides={onRetryWithOverrides}
                viewport={viewport}
                customWidthPx={customWidthPx}
                onViewportChange={onViewportChange}
                onCustomWidthChange={onCustomWidthChange}
                reloadNonce={reloadNonceByBranch?.[instances[1].branch_slug] ?? 0}
              />
            </div>
          </>
        ) : (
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
                isDraggingDivider={isDragging}
                latestLog={latestLogsByBranch?.[instances[0].branch_name]}
                onRetryWithOverrides={onRetryWithOverrides}
                viewport={viewport}
                customWidthPx={customWidthPx}
                onViewportChange={onViewportChange}
                onCustomWidthChange={onCustomWidthChange}
                reloadNonce={reloadNonceByBranch?.[instances[0].branch_slug] ?? 0}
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
              className={`group flex shrink-0 items-center justify-center bg-[#E5E7EB] transition-colors hover:bg-[#0891B2] ${
                orientation === "horizontal"
                  ? "w-1.5 cursor-col-resize"
                  : "h-1.5 cursor-row-resize"
              } ${isDragging ? "bg-[#0891B2]" : ""}`}
            >
              <span
                className={`rounded-full transition-colors ${
                  orientation === "horizontal" ? "h-8 w-0.5" : "h-0.5 w-8"
                } ${
                  isDragging ? "bg-[#FFFFFF]" : "bg-[#64748B]/40 group-hover:bg-[#FFFFFF]"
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
                        ? "border-l border-[#E5E7EB]"
                        : "border-t border-[#E5E7EB]"
                      : ""
                  }`}
                >
                  <BranchPreviewPane
                    instance={inst}
                    isDraggingDivider={isDragging}
                    latestLog={latestLogsByBranch?.[inst.branch_name]}
                    onRetryWithOverrides={onRetryWithOverrides}
                    viewport={viewport}
                    customWidthPx={customWidthPx}
                    onViewportChange={onViewportChange}
                    onCustomWidthChange={onCustomWidthChange}
                    reloadNonce={reloadNonceByBranch?.[inst.branch_slug] ?? 0}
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
