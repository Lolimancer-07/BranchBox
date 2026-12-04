import { describe, expect, it } from "vitest";
import { computeVirtualWindow } from "../lib/log-window";

describe("computeVirtualWindow", () => {
  it("renders all rows directly when below virtualization threshold", () => {
    const win = computeVirtualWindow({
      totalCount: 120,
      scrollTop: 0,
      viewportHeight: 320,
      autoScroll: true,
    });
    expect(win.virtualized).toBe(false);
    expect(win.startIdx).toBe(0);
    expect(win.endIdx).toBe(120);
    expect(win.topSpacerPx).toBe(0);
    expect(win.bottomSpacerPx).toBe(0);
  });

  it("windows 5000 lines cleanly when auto-scrolling at tail", () => {
    const win = computeVirtualWindow({
      totalCount: 5000,
      scrollTop: 0,
      viewportHeight: 330,
      autoScroll: true,
      rowHeight: 22,
      overscan: 20,
    });
    expect(win.virtualized).toBe(true);
    expect(win.endIdx).toBe(5000);
    expect(win.endIdx - win.startIdx).toBeLessThanOrEqual(60);
    expect(win.topSpacerPx).toBe(win.startIdx * 22);
    expect(win.bottomSpacerPx).toBe(0);
  });

  it("slides virtual slice across mid-buffer when user scrolls up", () => {
    const win = computeVirtualWindow({
      totalCount: 2000,
      scrollTop: 22000, // line 1000
      viewportHeight: 440,
      autoScroll: false,
      rowHeight: 22,
      overscan: 10,
    });
    expect(win.virtualized).toBe(true);
    expect(win.startIdx).toBe(990);
    expect(win.endIdx).toBe(1030);
    expect(win.topSpacerPx).toBe(990 * 22);
    expect(win.bottomSpacerPx).toBe((2000 - 1030) * 22);
  });
});

