"use client";

import { useEffect, useRef, useState } from "react";
import {
  Check,
  Copy,
  Maximize2,
  Minimize2,
  RotateCw,
  Trash2,
} from "lucide-react";
import { requestWsToken } from "../lib/auth-client";
import { copyTextToClipboard, extractXtermBufferText } from "../lib/clipboard";
import { getApiWsBase } from "./types";

export interface TerminalPaneProps {
  sessionId: string;
  instanceId?: string;
  branchName?: string;
  containerId?: string | null;
  terminalAvailable?: boolean;
  status?: string;
  isMaximized?: boolean;
  onToggleMaximize?: () => void;
  className?: string;
}

type ConnStatus = "connecting" | "connected" | "disconnected" | "error";

export function TerminalPane({
  sessionId,
  instanceId,
  branchName,
  containerId,
  terminalAvailable,
  status = "running",
  isMaximized,
  onToggleMaximize,
  className = "",
}: TerminalPaneProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const termRef = useRef<any>(null);
  const fitAddonRef = useRef<any>(null);
  const wsRef = useRef<WebSocket | null>(null);

  const [connStatus, setConnStatus] = useState<ConnStatus>("connecting");
  const termMountKey = `${sessionId}:${instanceId ?? ""}:${branchName ?? ""}`;
  const [termReadyKey, setTermReadyKey] = useState<string | null>(null);
  const termReady = termReadyKey === termMountKey;
  const [reconnectKey, setReconnectKey] = useState(0);
  const [copiedLabel, setCopiedLabel] = useState<string | null>(null);
  const [hasSelection, setHasSelection] = useState(false);
  const copiedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectAttemptsRef = useRef(0);

  const flashCopied = (label: string) => {
    if (copiedTimerRef.current) {
      clearTimeout(copiedTimerRef.current);
    }
    setCopiedLabel(label);
    copiedTimerRef.current = setTimeout(() => {
      setCopiedLabel(null);
      copiedTimerRef.current = null;
    }, 1500);
  };

  useEffect(() => {
    return () => {
      if (copiedTimerRef.current) {
        clearTimeout(copiedTimerRef.current);
      }
    };
  }, []);

  // 1. Mount xterm.js once per branch/session so scrollback survives transient reconnects (e.g. tmux re-attach).
  useEffect(() => {
    let isDisposed = false;
    let resizeObserver: ResizeObserver | null = null;
    let dataDisposable: { dispose: () => void } | null = null;
    let selectionDisposable: { dispose: () => void } | null = null;

    const setupTerminal = async () => {
      if (!containerRef.current) return;

      // Dynamically import xterm to avoid SSR window errors in Next.js
      const { Terminal } = await import("@xterm/xterm");
      const { FitAddon } = await import("@xterm/addon-fit");

      // Measure character cells only after the bundled font is ready, otherwise
      // xterm locks onto a fallback font and the terminal looks different by host.
      try {
        await document.fonts?.load('12.5px "JetBrains Mono"');
      } catch {
        // Fall back to the next font in the stack if the webfont cannot load.
      }

      if (isDisposed || !containerRef.current) return;

      // Clean existing terminal if any
      containerRef.current.innerHTML = "";

      const term = new Terminal({
        cursorBlink: true,
        cursorStyle: "bar",
        fontSize: 12.5,
        fontWeight: "400",
        fontWeightBold: "700",
        fontFamily:
          "'JetBrains Mono', 'Fira Code', 'Cascadia Code', Menlo, Monaco, 'Courier New', monospace",
        letterSpacing: 0,
        lineHeight: 1.25,
        scrollback: 10000,
        convertEol: true,
        theme: {
          background: "#FFFFFF",
          foreground: "#18181B",
          cursor: "#0891B2",
          cursorAccent: "#FFFFFF",
          selectionBackground: "rgba(8, 145, 178, 0.18)",
          black: "#18181B",
          red: "#B91C1C",
          green: "#047857",
          yellow: "#B45309",
          blue: "#1D4ED8",
          magenta: "#A21CAF",
          cyan: "#0E7490",
          white: "#A1A1AA",
          brightBlack: "#71717A",
          brightRed: "#DC2626",
          brightGreen: "#059669",
          brightYellow: "#D97706",
          brightBlue: "#2563EB",
          brightMagenta: "#C026D3",
          brightCyan: "#0891B2",
          brightWhite: "#52525B",
        },
      });

      const fitAddon = new FitAddon();
      term.loadAddon(fitAddon);
      term.open(containerRef.current);

      try {
        fitAddon.fit();
      } catch {
        // ignore initial layout calculation if not visible yet
      }

      termRef.current = term;
      fitAddonRef.current = fitAddon;
      setTermReadyKey(termMountKey);
      setHasSelection(Boolean(term.hasSelection?.()));

      if (typeof term.onSelectionChange === "function") {
        selectionDisposable = term.onSelectionChange(() => {
          if (!isDisposed) {
            setHasSelection(Boolean(term.hasSelection?.()));
          }
        });
      }

      if (typeof term.attachCustomKeyEventHandler === "function") {
        term.attachCustomKeyEventHandler((ev: KeyboardEvent) => {
          if (ev.type !== "keydown") return true;
          const key = ev.key.toLowerCase();
          const hasSel = Boolean(term.hasSelection?.());

          // Ctrl+Shift+C / Cmd+Shift+C copies selection, or the full buffer when nothing is selected.
          if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && !ev.altKey && key === "c") {
            const text = hasSel
              ? term.getSelection?.() ?? ""
              : extractXtermBufferText(term);
            if (text) {
              void copyTextToClipboard(text).then((ok) => {
                if (ok) flashCopied(hasSel ? "Copied" : "Copied All");
              });
            }
            return false;
          }

          // Ctrl+C copies when text is selected; otherwise passes ^C interrupt through to PTY.
          if (ev.ctrlKey && !ev.shiftKey && !ev.altKey && !ev.metaKey && key === "c" && hasSel) {
            const text = term.getSelection?.() ?? "";
            if (text) {
              void copyTextToClipboard(text).then((ok) => {
                if (ok) flashCopied("Copied");
              });
            }
            return false;
          }

          // Cmd+C on macOS copies selection or full terminal buffer.
          if (ev.metaKey && !ev.ctrlKey && !ev.shiftKey && !ev.altKey && key === "c") {
            const text = hasSel
              ? term.getSelection?.() ?? ""
              : extractXtermBufferText(term);
            if (text) {
              void copyTextToClipboard(text).then((ok) => {
                if (ok) flashCopied(hasSel ? "Copied" : "Copied All");
              });
            }
            return false;
          }

          // Ctrl+Shift+A or Cmd+A selects all terminal scrollback + viewport text.
          if (
            ((ev.ctrlKey && ev.shiftKey && !ev.metaKey) ||
              (ev.metaKey && !ev.ctrlKey && !ev.shiftKey)) &&
            !ev.altKey &&
            key === "a"
          ) {
            term.selectAll?.();
            return false;
          }

          return true;
        });
      }

      // Pipe terminal keyboard input into current WebSocket
      dataDisposable = term.onData((data) => {
        const activeWs = wsRef.current;
        if (activeWs && activeWs.readyState === WebSocket.OPEN) {
          activeWs.send(data);
        }
      });

      // Observe size changes of container
      if (typeof ResizeObserver !== "undefined" && containerRef.current) {
        resizeObserver = new ResizeObserver(() => {
          if (isDisposed) return;
          try {
            fitAddon.fit();
            const activeWs = wsRef.current;
            if (activeWs && activeWs.readyState === WebSocket.OPEN) {
              activeWs.send(
                JSON.stringify({
                  type: "resize",
                  cols: term.cols,
                  rows: term.rows,
                })
              );
            }
          } catch {}
        });
        resizeObserver.observe(containerRef.current);
      }
    };

    void setupTerminal();

    return () => {
      isDisposed = true;
      if (dataDisposable) {
        try {
          dataDisposable.dispose();
        } catch {}
        dataDisposable = null;
      }
      if (selectionDisposable) {
        try {
          selectionDisposable.dispose();
        } catch {}
        selectionDisposable = null;
      }
      if (resizeObserver) {
        resizeObserver.disconnect();
      }
      if (termRef.current) {
        try {
          termRef.current.dispose();
        } catch {}
        termRef.current = null;
      }
      fitAddonRef.current = null;
    };
  }, [sessionId, instanceId, branchName, termMountKey]);

  // 2. Manage WebSocket transport & auto-reconnect independently of xterm instance lifecycle.
  useEffect(() => {
    if (!termReady || !termRef.current) return;

    let wsDisposed = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    const term = termRef.current;
    const fitAddon = fitAddonRef.current;

    const connectWs = async () => {
      const isTermReady = terminalAvailable ?? (Boolean(containerId) || status === "running");
      if (!isTermReady) {
        setConnStatus("disconnected");
        return;
      }

      const wsToken = await requestWsToken(sessionId, ["terminal"]);
      if (wsDisposed) return;

      const wsBase = getApiWsBase();
      const params = new URLSearchParams();
      if (instanceId) params.set("instance_id", instanceId);
      if (branchName) params.set("branch", branchName);
      if (wsToken) params.set("token", wsToken);
      params.set("cols", String(term.cols || 80));
      params.set("rows", String(term.rows || 24));

      const endpoint = `${wsBase}/ws/sessions/${sessionId}/terminal?${params.toString()}`;

      setConnStatus("connecting");
      ws = new WebSocket(endpoint);
      wsRef.current = ws;

      ws.onopen = () => {
        if (wsDisposed) return;
        reconnectAttemptsRef.current = 0;
        setConnStatus("connected");
        try {
          fitAddon?.fit();
          ws?.send(
            JSON.stringify({
              type: "resize",
              cols: term.cols,
              rows: term.rows,
            })
          );
        } catch {}
      };

      ws.onmessage = (event) => {
        if (wsDisposed) return;
        if (typeof event.data === "string") {
          term.write(event.data);
        }
      };

      ws.onerror = () => {
        if (wsDisposed) return;
        setConnStatus("error");
      };

      ws.onclose = () => {
        if (wsDisposed) return;
        setConnStatus("disconnected");
        const containerActive = status === "running" || status === "starting";
        if (containerActive && isTermReady && reconnectAttemptsRef.current < 4) {
          const delayMs = Math.min(8_000, 1_000 * Math.pow(2, reconnectAttemptsRef.current));
          reconnectAttemptsRef.current += 1;
          reconnectTimer = setTimeout(() => {
            if (!wsDisposed) {
              setReconnectKey((k) => k + 1);
            }
          }, delayMs);
        }
      };
    };

    void connectWs();

    return () => {
      wsDisposed = true;
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
      }
      if (ws) {
        ws.close();
      }
      if (wsRef.current === ws) {
        wsRef.current = null;
      }
    };
  }, [termReady, sessionId, instanceId, branchName, containerId, terminalAvailable, status, reconnectKey]);

  const handleClear = () => {
    if (termRef.current) {
      termRef.current.clear();
      setHasSelection(false);
    }
  };

  const handleReconnect = () => {
    setReconnectKey((k) => k + 1);
  };

  const handleCopySelection = async () => {
    const term = termRef.current;
    if (!term || !term.hasSelection?.()) return;
    const text = term.getSelection?.() ?? "";
    if (!text) return;
    if (await copyTextToClipboard(text)) {
      flashCopied("Copied");
    }
    term.focus?.();
  };

  const handleCopyAll = async () => {
    const term = termRef.current;
    if (!term) return;
    const text = extractXtermBufferText(term);
    if (!text) return;
    const lineCount = text.split("\n").length;
    if (await copyTextToClipboard(text)) {
      flashCopied(`Copied ${lineCount}`);
    }
    term.focus?.();
  };

  return (
    <div
      className={`flex h-full w-full flex-col bg-[#FFFFFF] font-mono text-[12px] text-[#18181B] ${className}`}
    >
      {/* Terminal sub-header bar */}
      <div className="flex h-7 shrink-0 items-center justify-between border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1">
        <div className="flex items-center gap-2">
          {/* Status badge */}
          <span className="inline-flex items-center gap-1.5 font-mono text-[10.5px]">
            <span
              className={`h-2 w-2 rounded-full ${
                connStatus === "connected"
                  ? "bg-[#0891B2]"
                  : connStatus === "connecting"
                  ? "animate-pulse bg-[#D97706]"
                  : "bg-[#DC2626]"
              }`}
            />
            <span className="text-[#52525B]">
              {connStatus === "connected"
                ? "Connected"
                : connStatus === "connecting"
                ? "Connecting PTY..."
                : connStatus === "error"
                ? "Connection Error"
                : "Disconnected"}
            </span>
          </span>

          <span className="text-[#D4D4D8]">|</span>

          {branchName && (
            <span className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 text-[10px] text-[#18181B]">
              branch: <span className="text-[#0891B2]">{branchName}</span>
            </span>
          )}

          <span className="hidden text-[10.5px] text-[#71717A] md:inline">
            /bin/bash (isolated sandbox)
          </span>
        </div>

        <div className="flex items-center gap-1">
          {hasSelection && (
            <button
              type="button"
              onClick={() => void handleCopySelection()}
              title="Copy selected terminal output (Ctrl+Shift+C)"
              aria-label="Copy selected terminal output"
              className="inline-flex items-center gap-1 rounded border border-[#A5F3FC] bg-[#ECFEFF] px-1.5 py-0.5 text-[10.5px] font-medium text-[#0E7490] transition-colors hover:bg-[#CFFAFE]"
            >
              {copiedLabel === "Copied" ? (
                <Check className="h-3 w-3 text-[#10B981]" />
              ) : (
                <Copy className="h-3 w-3" />
              )}
              <span className="hidden sm:inline">
                {copiedLabel === "Copied" ? "Copied" : "Copy Sel"}
              </span>
            </button>
          )}

          <button
            type="button"
            onClick={() => void handleCopyAll()}
            title="Copy all terminal scrollback & output (Ctrl+Shift+C when unselected)"
            aria-label="Copy all terminal output"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[#52525B] transition-colors hover:bg-[#E4E4E7] hover:text-[#18181B]"
          >
            {copiedLabel && copiedLabel !== "Copied" ? (
              <Check className="h-3 w-3 text-[#10B981]" />
            ) : (
              <Copy className="h-3 w-3" />
            )}
            <span className="hidden sm:inline">
              {copiedLabel && copiedLabel !== "Copied" ? copiedLabel : "Copy All"}
            </span>
          </button>

          <button
            type="button"
            onClick={handleClear}
            title="Clear terminal screen"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[#52525B] transition-colors hover:bg-[#E4E4E7] hover:text-[#18181B]"
          >
            <Trash2 className="h-3 w-3" />
            <span className="hidden sm:inline">Clear</span>
          </button>

          <button
            type="button"
            onClick={handleReconnect}
            title="Restart terminal session"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[#52525B] transition-colors hover:bg-[#E4E4E7] hover:text-[#18181B]"
          >
            <RotateCw className="h-3 w-3" />
            <span className="hidden sm:inline">Restart Shell</span>
          </button>

          {onToggleMaximize && (
            <button
              type="button"
              onClick={onToggleMaximize}
              title={isMaximized ? "Restore height" : "Maximize terminal"}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[#52525B] transition-colors hover:bg-[#E4E4E7] hover:text-[#18181B]"
            >
              {isMaximized ? (
                <Minimize2 className="h-3 w-3" />
              ) : (
                <Maximize2 className="h-3 w-3" />
              )}
            </button>
          )}
        </div>
      </div>

      {/* Terminal DOM mount container */}
      <div
        ref={containerRef}
        className="relative min-h-0 flex-1 overflow-hidden bg-[#FFFFFF] p-2"
        style={{ minHeight: "120px" }}
      />
    </div>
  );
}
