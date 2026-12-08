"use client";

import { Monitor, Smartphone, Tablet } from "lucide-react";
import { ViewportMode } from "../lib/workspace-format";

interface ViewportSwitcherProps {
  viewport: ViewportMode;
  customWidthPx?: number;
  onChange: (mode: ViewportMode) => void;
  synced?: boolean;
}

export function ViewportSwitcher({
  viewport,
  customWidthPx,
  onChange,
  synced = false,
}: ViewportSwitcherProps) {
  return (
    <div
      role="group"
      aria-label={synced ? "Synced preview viewport width" : "Preview viewport width"}
      className="inline-flex h-7 shrink-0 items-center rounded-md border border-[#E5E7EB] bg-[#F1F5F9] p-0.5"
    >
      <button
        type="button"
        onClick={() => onChange("full")}
        aria-label="Full desktop viewport"
        aria-pressed={viewport === "full"}
        title={synced ? "Desktop viewport (synced)" : "Desktop viewport"}
        className={`inline-flex h-5 w-6 items-center justify-center rounded-[4px] transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
          viewport === "full"
            ? "border border-[#E5E7EB] bg-[#FFFFFF] text-[#111827]"
            : "text-[#64748B] hover:text-[#111827]"
        }`}
      >
        <Monitor className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        onClick={() => onChange("tablet")}
        aria-label="Tablet 768px viewport"
        aria-pressed={viewport === "tablet"}
        title={synced ? "768px tablet viewport (synced)" : "768px tablet viewport"}
        className={`inline-flex h-5 w-6 items-center justify-center rounded-[4px] transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
          viewport === "tablet"
            ? "border border-[#E5E7EB] bg-[#FFFFFF] text-[#111827]"
            : "text-[#64748B] hover:text-[#111827]"
        }`}
      >
        <Tablet className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        onClick={() => onChange("mobile")}
        aria-label="Mobile 390px viewport"
        aria-pressed={viewport === "mobile"}
        title={synced ? "390px mobile viewport (synced)" : "390px mobile viewport"}
        className={`inline-flex h-5 w-6 items-center justify-center rounded-[4px] transition-colors duration-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
          viewport === "mobile"
            ? "border border-[#E5E7EB] bg-[#FFFFFF] text-[#111827]"
            : "text-[#64748B] hover:text-[#111827]"
        }`}
      >
        <Smartphone className="h-3.5 w-3.5" />
      </button>
      {viewport === "custom" && customWidthPx ? (
        <span
          title="Custom dragged width (select Desktop or double-click edge handles to reset)"
          className="rounded-[4px] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#0891B2]"
        >
          {customWidthPx}px
        </span>
      ) : null}
    </div>
  );
}
