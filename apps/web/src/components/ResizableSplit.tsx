"use client";

import { ReactNode, useEffect, useRef, useState } from "react";

interface ResizableSplitProps {
  direction: "horizontal" | "vertical";
  initialPercent?: number;
  minPercent?: number;
  maxPercent?: number;
  first: ReactNode;
  second: ReactNode;
  className?: string;
}

export function ResizableSplit({
  direction,
  initialPercent = 50,
  minPercent = 18,
  maxPercent = 82,
  first,
  second,
  className = "",
}: ResizableSplitProps) {
  const [percent, setPercent] = useState(initialPercent);
  const [isDragging, setIsDragging] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!isDragging) return;

    const handleMove = (e: MouseEvent) => {
      if (!containerRef.current) return;
      const rect = containerRef.current.getBoundingClientRect();
      const raw =
        direction === "horizontal"
          ? ((e.clientX - rect.left) / Math.max(rect.width, 1)) * 100
          : ((e.clientY - rect.top) / Math.max(rect.height, 1)) * 100;
      setPercent(Math.min(maxPercent, Math.max(minPercent, raw)));
    };

    const stopDragging = () => setIsDragging(false);

    window.addEventListener("mousemove", handleMove);
    window.addEventListener("mouseup", stopDragging);
    window.addEventListener("blur", stopDragging);
    return () => {
      window.removeEventListener("mousemove", handleMove);
      window.removeEventListener("mouseup", stopDragging);
      window.removeEventListener("blur", stopDragging);
    };
  }, [isDragging, direction, minPercent, maxPercent]);

  const isHorizontal = direction === "horizontal";

  return (
    <div
      ref={containerRef}
      className={`flex min-h-0 min-w-0 flex-1 ${
        isHorizontal ? "flex-row" : "flex-col"
      } ${className}`}
    >
      {isDragging && (
        <div
          className={`fixed inset-0 z-50 select-none ${
            isHorizontal ? "cursor-col-resize" : "cursor-row-resize"
          }`}
        />
      )}

      <div
        style={{
          flexBasis: `${percent}%`,
          flexGrow: 0,
          flexShrink: 0,
        }}
        className="flex min-h-0 min-w-0 flex-col overflow-hidden"
      >
        {first}
      </div>

      <div
        role="separator"
        aria-orientation={isHorizontal ? "vertical" : "horizontal"}
        onMouseDown={(e) => {
          e.preventDefault();
          setIsDragging(true);
        }}
        onDoubleClick={() => setPercent(initialPercent)}
        title={`Drag to resize · Double-click to reset (${initialPercent}/${100 - initialPercent})`}
        className={`group relative flex shrink-0 items-center justify-center bg-[#E4E4E7] transition-colors hover:bg-[#0891B2] ${
          isHorizontal ? "w-1.5 cursor-col-resize" : "h-1.5 cursor-row-resize"
        } ${isDragging ? "bg-[#0891B2]" : ""}`}
      >
        <span
          className={`rounded-full transition-colors ${
            isHorizontal ? "h-8 w-0.5" : "h-0.5 w-8"
          } ${
            isDragging
              ? "bg-[#FFFFFF]"
              : "bg-[#52525B]/40 group-hover:bg-[#FFFFFF]"
          }`}
        />
      </div>

      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {second}
      </div>
    </div>
  );
}
