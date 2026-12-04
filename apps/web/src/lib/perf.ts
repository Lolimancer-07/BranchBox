/**
 * Lightweight Performance API helpers for the session workspace.
 *
 * Marks are prefixed with `branchbox:` so browser traces and the benchmark
 * harness can filter them easily. All helpers are no-ops during SSR and when
 * the browser does not support the Performance API.
 */

const PREFIX = "branchbox:";

function supported(): boolean {
  return (
    typeof performance !== "undefined" &&
    typeof performance.mark === "function" &&
    typeof performance.measure === "function"
  );
}

export function mark(name: string): void {
  if (!supported()) return;
  try {
    performance.mark(`${PREFIX}${name}`);
  } catch {
    // Ignore duplicate or unsupported marks.
  }
}

export function measure(name: string, start: string, end?: string): void {
  if (!supported()) return;
  try {
    performance.measure(
      `${PREFIX}${name}`,
      `${PREFIX}${start}`,
      end ? `${PREFIX}${end}` : undefined
    );
  } catch {
    // A missing start mark should never break the workspace.
  }
}

export function markAndMeasure(name: string, start: string): void {
  mark(name);
  measure(name, start, name);
}
