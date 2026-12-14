const DEFAULT_SUPPORT_EMAIL = "sibani@branchbox.tech";

export const SUPPORT_EMAIL =
  (process.env.NEXT_PUBLIC_SUPPORT_EMAIL || "").trim() || DEFAULT_SUPPORT_EMAIL;

export function getSupportMailtoHref(subject?: string): string {
  const base = `mailto:${SUPPORT_EMAIL}`;
  if (!subject || !subject.trim()) {
    return base;
  }
  return `${base}?subject=${encodeURIComponent(subject.trim())}`;
}
