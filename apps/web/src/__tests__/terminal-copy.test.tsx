import "@testing-library/jest-dom/vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  copyTextToClipboard,
  extractXtermBufferText,
  formatLogEntriesForCopy,
} from "../lib/clipboard";

const mockTermState = vi.hoisted(() => ({
  instances: [] as Array<{
    cols: number;
    rows: number;
    selection: string;
    wrappedLines: Array<{ text: string; isWrapped: boolean }>;
    keyHandler: ((ev: KeyboardEvent) => boolean) | null;
    selectionCb: (() => void) | null;
    selectAll: ReturnType<typeof vi.fn>;
    focus: ReturnType<typeof vi.fn>;
  }>,
}));

vi.mock("../lib/auth-client", () => ({
  requestWsToken: vi.fn().mockResolvedValue("ws-tok-test"),
}));

vi.mock("@xterm/xterm", () => ({
  Terminal: class MockXterm {
    cols = 80;
    rows = 24;
    selection = "";
    wrappedLines: Array<{ text: string; isWrapped: boolean }> = [
      { text: "$ npm run build", isWrapped: false },
      {
        text: "GET / 200 in 24ms — long-line-that-wrapped-",
        isWrapped: false,
      },
      { text: "seamlessly across columns", isWrapped: true },
      { text: "", isWrapped: false },
    ];
    keyHandler: ((ev: KeyboardEvent) => boolean) | null = null;
    selectionCb: (() => void) | null = null;
    open = vi.fn();
    write = vi.fn();
    writeln = vi.fn();
    clear = vi.fn();
    dispose = vi.fn();
    focus = vi.fn();
    selectAll = vi.fn();
    loadAddon = vi.fn();
    onData = vi.fn(() => ({ dispose: vi.fn() }));
    onSelectionChange = vi.fn((cb: () => void) => {
      this.selectionCb = cb;
      return { dispose: vi.fn() };
    });
    attachCustomKeyEventHandler = vi.fn((handler: (ev: KeyboardEvent) => boolean) => {
      this.keyHandler = handler;
    });
    hasSelection = vi.fn(() => Boolean(this.selection));
    getSelection = vi.fn(() => this.selection);
    buffer = {
      active: {
        get length() {
          return mockTermState.instances[mockTermState.instances.length - 1]
            ?.wrappedLines.length ?? 0;
        },
        getLine: (idx: number) => {
          const item = this.wrappedLines[idx];
          if (!item) return undefined;
          return {
            isWrapped: item.isWrapped,
            translateToString: (trimRight?: boolean) =>
              trimRight ? item.text.replace(/\s+$/, "") : item.text,
          };
        },
      },
    };
    constructor() {
      mockTermState.instances.push(this);
    }
  },
}));

vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class MockFitAddon {
    fit = vi.fn();
  },
}));

import { MultiBranchLogDrawer, StreamLogItem } from "../components/MultiBranchLogDrawer";
import { TerminalPane } from "../components/TerminalPane";

describe("clipboard utility and terminal/log full-copy optimization", () => {
  beforeEach(() => {
    mockTermState.instances = [];
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("unwraps soft-wrapped xterm buffer lines cleanly and falls back to execCommand on HTTP origins", async () => {
    const fakeTerm = {
      buffer: {
        active: {
          length: 5,
          getLine: (idx: number) => {
            const rows = [
              { text: "npm run dev   ", isWrapped: false },
              { text: "error in components/file ", isWrapped: false },
              { text: "name.tsx:42   ", isWrapped: true },
              { text: "", isWrapped: false },
              { text: "   ", isWrapped: false },
            ];
            const r = rows[idx];
            return r
              ? {
                  isWrapped: r.isWrapped,
                  translateToString: (trimRight?: boolean) =>
                    trimRight ? r.text.replace(/\s+$/, "") : r.text,
                }
              : undefined;
          },
        },
      },
    };

    expect(extractXtermBufferText(fakeTerm)).toBe(
      "npm run dev\nerror in components/file name.tsx:42"
    );

    // Simulate insecure HTTP origin (e.g., http://branchbox.localtest.me) where navigator.clipboard is missing
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });
    const execMock = vi.fn(() => true);
    document.execCommand = execMock;

    try {
      const ok = await copyTextToClipboard("copied via fallback");
      expect(ok).toBe(true);
      expect(execMock).toHaveBeenCalledWith("copy");
    } finally {
      Object.defineProperty(navigator, "clipboard", {
        value: originalClipboard,
        configurable: true,
      });
    }
  });

  it("lets users copy the entire terminal buffer with 1 click or Ctrl+Shift+C, and copies selection on Ctrl+C without killing PTY", async () => {
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: writeTextMock },
      configurable: true,
    });

    render(
      <TerminalPane
        sessionId="sess-copy"
        instanceId="sess-copy-0"
        branchName="main"
        containerId="cid-copy"
        terminalAvailable={true}
        status="running"
      />
    );

    await waitFor(() => expect(mockTermState.instances.length).toBe(1));
    const term = mockTermState.instances[0];

    // 1. Clicking "Copy All" with nothing selected copies the full unwrapped buffer
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy all terminal output" }));
    });
    expect(writeTextMock).toHaveBeenCalledWith(
      "$ npm run build\nGET / 200 in 24ms — long-line-that-wrapped-seamlessly across columns"
    );
    expect(screen.getByText("Copied 2")).toBeInTheDocument();
    expect(term.focus).toHaveBeenCalled();

    // 2. Ctrl+Shift+C when unselected copies full buffer and intercepts key from PTY
    writeTextMock.mockClear();
    const ctrlShiftCEvent = new KeyboardEvent("keydown", {
      key: "C",
      ctrlKey: true,
      shiftKey: true,
    });
    expect(term.keyHandler?.(ctrlShiftCEvent)).toBe(false);
    await waitFor(() => expect(writeTextMock).toHaveBeenCalledTimes(1));

    // 3. Ctrl+C without selection passes through to PTY (SIGINT)
    writeTextMock.mockClear();
    const ctrlCEvent = new KeyboardEvent("keydown", { key: "c", ctrlKey: true });
    expect(term.keyHandler?.(ctrlCEvent)).toBe(true);
    expect(writeTextMock).not.toHaveBeenCalled();

    // 4. Selecting text surfaces Copy Sel button and intercepts Ctrl+C to copy selection
    act(() => {
      term.selection = "selected error snippet";
      term.selectionCb?.();
    });
    expect(
      screen.getByRole("button", { name: "Copy selected terminal output" })
    ).toBeInTheDocument();

    expect(term.keyHandler?.(new KeyboardEvent("keydown", { key: "c", ctrlKey: true }))).toBe(
      false
    );
    await waitFor(() =>
      expect(writeTextMock).toHaveBeenCalledWith("selected error snippet")
    );

    // 5. Ctrl+Shift+A triggers selectAll()
    expect(
      term.keyHandler?.(
        new KeyboardEvent("keydown", { key: "A", ctrlKey: true, shiftKey: true })
      )
    ).toBe(false);
    expect(term.selectAll).toHaveBeenCalledTimes(1);
  });

  it("copies all filtered logs in MultiBranchLogDrawer even when virtualized (>200 rows) via button or Ctrl+A / Ctrl+Shift+C", async () => {
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: writeTextMock },
      configurable: true,
    });

    const entries: StreamLogItem[] = Array.from({ length: 260 }, (_, idx) => ({
      id: `log-${idx}`,
      branch: "main",
      service: idx % 2 === 0 ? "web" : "api",
      timestamp: "2026-12-09T12:00:00.000Z",
      line: `log line #${idx + 1}`,
    }));

    render(
      <MultiBranchLogDrawer
        branches={["main"]}
        serviceNames={["web", "api"]}
        logs={entries}
        wsState="live"
        onClear={vi.fn()}
        sessionId="sess-1"
      />
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy all logs" }));
    });

    const expectedAll = formatLogEntriesForCopy(entries);
    expect(writeTextMock).toHaveBeenCalledWith(expectedAll);
    expect(writeTextMock.mock.calls[0][0].split("\n")).toHaveLength(260);
    expect(screen.getByText("Copied 260")).toBeInTheDocument();

    // Filter to [web] (130 entries) and test Ctrl+A then Ctrl+C inside log viewport
    writeTextMock.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "[web]" }));
    const viewport = screen.getByLabelText("Build and runtime logs output");
    fireEvent.keyDown(viewport, { key: "a", ctrlKey: true });
    await act(async () => {
      fireEvent.keyDown(viewport, { key: "c", ctrlKey: true });
    });

    await waitFor(() => expect(writeTextMock).toHaveBeenCalledTimes(1));
    const webLines = writeTextMock.mock.calls[0][0].split("\n");
    expect(webLines).toHaveLength(130);
    expect(webLines.every((ln: string) => ln.includes("[web]"))).toBe(true);
  });
});
