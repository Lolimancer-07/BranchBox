export interface XtermBufferLineLike {
  isWrapped?: boolean;
  translateToString: (trimRight?: boolean, startColumn?: number, endColumn?: number) => string;
}

export interface XtermBufferLike {
  length: number;
  getLine: (y: number) => XtermBufferLineLike | undefined;
}

export interface XtermTerminalLike {
  buffer?: {
    active?: XtermBufferLike;
  };
  hasSelection?: () => boolean;
  getSelection?: () => string;
}

export interface CopyableLogEntry {
  timestamp: string;
  branch: string;
  service: string;
  line: string;
}

/**
 * Copy text to the system clipboard with an off-screen textarea fallback for
 * non-HTTPS origins (e.g. http://branchbox.localtest.me) where navigator.clipboard
 * may be unavailable or denied.
 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;

  if (
    typeof navigator !== "undefined" &&
    navigator.clipboard &&
    typeof navigator.clipboard.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback on insecure contexts or denied permissions.
    }
  }

  if (typeof document === "undefined" || !document.body) {
    return false;
  }

  const prevFocus =
    document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  textarea.style.pointerEvents = "none";

  document.body.appendChild(textarea);
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    return typeof document.execCommand === "function"
      ? Boolean(document.execCommand("copy"))
      : false;
  } catch {
    return false;
  } finally {
    document.body.removeChild(textarea);
    if (prevFocus && prevFocus.isConnected) {
      try {
        prevFocus.focus({ preventScroll: true });
      } catch {
        // Ignore focus restoration errors.
      }
    }
  }
}

/**
 * Extract the entire active xterm buffer while rejoining soft-wrapped rows
 * cleanly and trimming trailing blank viewport rows.
 */
export function extractXtermBufferText(term: XtermTerminalLike | null | undefined): string {
  const active = term?.buffer?.active;
  if (!active || typeof active.getLine !== "function" || active.length <= 0) {
    return term?.hasSelection?.() ? term.getSelection?.() ?? "" : "";
  }

  const logicalLines: string[] = [];
  for (let i = 0; i < active.length; i += 1) {
    const line = active.getLine(i);
    if (!line) continue;
    const nextWrapped = i + 1 < active.length ? Boolean(active.getLine(i + 1)?.isWrapped) : false;
    // Preserve trailing spaces on rows that continue onto the next wrapped row.
    const segment = line.translateToString(!nextWrapped);
    if (line.isWrapped && logicalLines.length > 0) {
      logicalLines[logicalLines.length - 1] += segment;
    } else {
      logicalLines.push(segment);
    }
  }

  while (logicalLines.length > 0 && logicalLines[logicalLines.length - 1] === "") {
    logicalLines.pop();
  }

  return logicalLines.join("\n");
}

function formatLogTimestamp(iso: string): string {
  try {
    return new Date(iso).toLocaleTimeString([], {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "--:--:--";
  }
}

export function formatLogEntriesForCopy(entries: CopyableLogEntry[]): string {
  return entries
    .map(
      (entry) =>
        `${formatLogTimestamp(entry.timestamp)} [${entry.branch}] [${entry.service}] ${entry.line}`
    )
    .join("\n");
}
