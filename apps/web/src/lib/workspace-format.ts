import { DetectedStack, ResourceProfile, SecurityPosture } from "../components/types";

export type ViewportMode = "full" | "tablet" | "mobile" | "custom";

export function formatRemaining(targetIso: string | null | undefined, nowMs: number): string {
  if (!targetIso) return "--:--";
  const targetMs = Date.parse(targetIso);
  if (Number.isNaN(targetMs)) return "--:--";
  const diffSec = Math.max(0, Math.floor((targetMs - nowMs) / 1000));
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function isAtMaxTtlCap(expiresAt?: string | null, maxExpiresAt?: string | null): boolean {
  if (!expiresAt || !maxExpiresAt) return false;
  const expMs = Date.parse(expiresAt);
  const maxMs = Date.parse(maxExpiresAt);
  if (Number.isNaN(expMs) || Number.isNaN(maxMs)) return false;
  return Math.abs(expMs - maxMs) < 15_000;
}

export function computeTtlProgressPercent(
  expiresAt?: string | null,
  createdAt?: string | null,
  maxExpiresAt?: string | null,
  nowMs: number = Date.now()
): number {
  if (!expiresAt) return 0;
  const expMs = Date.parse(expiresAt);
  if (Number.isNaN(expMs)) return 0;
  const remainingMs = Math.max(0, expMs - nowMs);
  const maxMs = maxExpiresAt ? Date.parse(maxExpiresAt) : NaN;
  const startMs = createdAt ? Date.parse(createdAt) : NaN;
  const baselineMs =
    !Number.isNaN(maxMs) && !Number.isNaN(startMs) && maxMs > startMs
      ? maxMs - startMs
      : 60 * 60 * 1000;
  return Math.min(100, Math.max(0, Math.round((remainingMs / baselineMs) * 100)));
}

export function formatDurationMs(ms?: number | null): string | null {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) {
    return null;
  }
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

export function formatResourceLabel(
  resourceProfile?: ResourceProfile,
  posture?: SecurityPosture | null
): string {
  if (posture) {
    const rawMem = posture.mem_limit.trim().toLowerCase();
    const memText = rawMem.endsWith("g")
      ? `${rawMem.slice(0, -1)} GB`
      : rawMem.endsWith("m")
        ? `${rawMem.slice(0, -1)} MB`
        : posture.mem_limit;
    const vcpus = (posture.nano_cpus / 1_000_000_000).toFixed(1);
    return `${memText} · ${vcpus} vCPU`;
  }
  switch (resourceProfile) {
    case "polyglot_ml":
    case "ml":
      return "3 GB · 2.0 vCPU";
    case "large":
      return "1 GB · 1.0 vCPU";
    case "small":
      return "256 MB · 0.5 vCPU";
    case "standard":
    default:
      return "512 MB · 1.0 vCPU";
  }
}

export function extractDetectedStackTags(stack?: DetectedStack | null): string[] {
  if (!stack) return [];
  const tags = [...(stack.languages ?? [])];
  if (stack.has_c && !tags.some((t) => /\bc\b|\bc\+\+/i.test(t))) {
    tags.push("C");
  }
  if (stack.has_mosquitto && !tags.some((t) => /mqtt|mosquitto/i.test(t))) {
    tags.push("MQTT");
  }
  return Array.from(new Set(tags));
}
