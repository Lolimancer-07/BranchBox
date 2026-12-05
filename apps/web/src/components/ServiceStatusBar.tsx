"use client";

import {
  BuildMode,
  DetectedStack,
  ResourceProfile,
  SecurityPosture,
  ServiceHealth,
  SupervisorState,
} from "./types";

interface ServiceStatusBarProps {
  mode?: BuildMode;
  resourceProfile?: ResourceProfile;
  securityPosture?: SecurityPosture | null;
  detectedStack?: DetectedStack | null;
  services: ServiceHealth[];
  secondaryUrls?: Record<string, string>;
}

function formatResourceLabel(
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

function getServiceDotClass(state: SupervisorState): string {
  switch (state) {
    case "RUNNING":
      return "bg-[#0891B2]";
    case "FATAL":
    case "EXITED":
    case "BACKOFF":
      return "bg-[#DC2626]";
    case "STARTING":
    case "STOPPING":
    case "STOPPED":
    case "UNKNOWN":
    default:
      return "bg-[#52525B]";
  }
}

export function ServiceStatusBar({
  mode,
  resourceProfile,
  securityPosture,
  detectedStack,
  services,
  secondaryUrls,
}: ServiceStatusBarProps) {
  const languages = detectedStack?.languages ?? [];
  const hasContent =
    services.length > 0 || languages.length > 0 || resourceProfile !== undefined;

  if (!hasContent) {
    return null;
  }

  const isHeavyProfile = resourceProfile === "polyglot_ml" || resourceProfile === "ml";
  const memoryLabel = formatResourceLabel(resourceProfile, securityPosture);
  const secondaryEntries = Object.entries(secondaryUrls ?? {});

  const modeLabels: Record<BuildMode, string> = {
    polyglot_supervisor: "supervisord",
    native_dockerfile: "dockerfile",
    static_html: "nginx-static",
    recipe: "recipe",
    nixpacks: "nixpacks",
  };

  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1 text-[11px]">
      <div className="flex flex-wrap items-center gap-1.5">
        {mode && (
          <span className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[#18181B]">
            {modeLabels[mode] ?? mode}
          </span>
        )}

        <span
          className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium ${
            isHeavyProfile
              ? "border-[#0891B2]/40 bg-[#0891B2]/10 text-[#0891B2]"
              : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B]"
          }`}
        >
          {memoryLabel}
        </span>

        {languages.map((lang) => (
          <span
            key={lang}
            className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]"
          >
            {lang}
          </span>
        ))}
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        {services.map((svc) => {
          const titleParts = [`${svc.name}: ${svc.state}`];
          if (svc.pid) titleParts.push(`pid ${svc.pid}`);
          if (svc.uptime) titleParts.push(`uptime ${svc.uptime}`);
          if (svc.detail) titleParts.push(svc.detail);

          return (
            <span
              key={svc.name}
              title={titleParts.join(" · ")}
              className="inline-flex items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[10.5px] text-[#18181B]"
            >
              <span className={`h-1.5 w-1.5 rounded-full ${getServiceDotClass(svc.state)}`} />
              <span>{svc.name}</span>
              {svc.port && <span className="text-[#52525B]">:{svc.port}</span>}
            </span>
          );
        })}

        {secondaryEntries.map(([key, url]) => (
          <a
            key={key}
            href={url.startsWith("ws://") ? url.replace(/^ws:/, "http:") : url}
            target="_blank"
            rel="noopener noreferrer"
            title={`${key}: ${url}`}
            className="rounded border border-[#0891B2]/30 bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] text-[#0891B2] transition-colors hover:border-[#0891B2]"
          >
            {key}
          </a>
        ))}
      </div>
    </div>
  );
}
