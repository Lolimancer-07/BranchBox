"use client";

import { RefObject, useCallback, useEffect, useMemo, useState } from "react";

export interface VirtualWindow {
  startIdx: number;
  endIdx: number;
  topSpacerPx: number;
  bottomSpacerPx: number;
  virtualized: boolean;
}

export interface ComputeVirtualWindowInput {
  totalCount: number;
  scrollTop: number;
  viewportHeight: number;
  autoScroll: boolean;
  rowHeight?: number;
  overscan?: number;
  threshold?: number;
}

export function computeVirtualWindow({
  totalCount,
  scrollTop,
  viewportHeight,
  autoScroll,
  rowHeight = 22,
  overscan = 24,
  threshold = 200,
}: ComputeVirtualWindowInput): VirtualWindow {
  if (totalCount <= threshold) {
    return {
      startIdx: 0,
      endIdx: totalCount,
      topSpacerPx: 0,
      bottomSpacerPx: 0,
      virtualized: false,
    };
  }

  const safeRowHeight = Math.max(12, rowHeight);
  const safeViewport = Math.max(240, viewportHeight || 320);
  const visibleCount = Math.ceil(safeViewport / safeRowHeight);

  let startIdx: number;
  let endIdx: number;
  if (autoScroll) {
    endIdx = totalCount;
    startIdx = Math.max(0, totalCount - (visibleCount + overscan * 2));
  } else {
    const rawStart = Math.floor(Math.max(0, scrollTop) / safeRowHeight);
    startIdx = Math.max(0, rawStart - overscan);
    endIdx = Math.min(totalCount, rawStart + visibleCount + overscan);
  }

  return {
    startIdx,
    endIdx,
    topSpacerPx: startIdx * safeRowHeight,
    bottomSpacerPx: Math.max(0, (totalCount - endIdx) * safeRowHeight),
    virtualized: true,
  };
}

export function useVirtualLogWindow(
  scrollRef: RefObject<HTMLDivElement | null>,
  totalCount: number,
  autoScroll: boolean,
  enabled = true
): {
  windowSlice: VirtualWindow;
  handleScroll: () => void;
} {
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(320);

  const handleScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    setScrollTop(el.scrollTop);
    if (el.clientHeight > 0) {
      setViewportHeight(el.clientHeight);
    }
  }, [scrollRef]);

  useEffect(() => {
    if (!enabled) return;
    const el = scrollRef.current;
    if (!el) return;
    if (el.clientHeight > 0) {
      setViewportHeight(el.clientHeight);
    }
    if (typeof ResizeObserver === "undefined") {
      return;
    }
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect.height > 0) {
          setViewportHeight(entry.contentRect.height);
        }
      }
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [scrollRef, enabled]);

  const windowSlice = useMemo(
    () =>
      computeVirtualWindow({
        totalCount,
        scrollTop,
        viewportHeight,
        autoScroll,
      }),
    [totalCount, scrollTop, viewportHeight, autoScroll]
  );

  return { windowSlice, handleScroll };
}

