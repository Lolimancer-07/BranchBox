"use client";

import { useEffect, useState } from "react";
import { GitBranch, GitCompare, Play, Sparkles } from "lucide-react";
import { DemoPreset, SandboxSession, getApiHttpBase } from "./types";

interface DemoShowcaseCardsProps {
  onSessionCreated: (session: SandboxSession) => void;
}

export function DemoShowcaseCards({ onSessionCreated }: DemoShowcaseCardsProps) {
  const [demos, setDemos] = useState<DemoPreset[]>([]);
  const [loading, setLoading] = useState(true);
  const [launchingId, setLaunchingId] = useState<string | null>(null);
  const [launchError, setLaunchError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    fetch(`${getApiHttpBase()}/api/demos`, { cache: "no-store" })
      .then(async (res) => {
        if (!res.ok) return [];
        const data = (await res.json()) as DemoPreset[];
        return Array.isArray(data) ? data : [];
      })
      .then((list) => {
        if (active) setDemos(list);
      })
      .catch(() => {})
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  const handleLaunchDemo = async (demo: DemoPreset) => {
    setLaunchError(null);
    setLaunchingId(demo.id);
    try {
      const branches = [demo.base_branch];
      if (demo.compare_branch && demo.compare_branch !== demo.base_branch) {
        branches.push(demo.compare_branch);
      }
      const res = await fetch(`${getApiHttpBase()}/api/sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          repo_url: demo.repo_url,
          branches,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Failed to launch demo (HTTP ${res.status}).`);
      }
      onSessionCreated(data as SandboxSession);
    } catch (err) {
      setLaunchError(err instanceof Error ? err.message : "Failed to launch demo sandbox.");
      setLaunchingId(null);
    }
  };

  if (loading || demos.length === 0) {
    return null;
  }

  return (
    <div className="w-full max-w-3xl rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-5">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Sparkles className="h-4 w-4 text-[#0891B2]" />
          <h2 className="text-xs font-semibold uppercase tracking-wide text-[#18181B]">
            Featured One-Click Demos
          </h2>
        </div>
        <span className="font-mono text-[10.5px] text-[#52525B]">
          Pre-warmed base images ready
        </span>
      </div>

      {launchError && (
        <div
          role="alert"
          className="mb-3 flex items-center justify-between rounded-md border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-1.5 text-xs text-[#B91C1C]"
        >
          <span>{launchError}</span>
          <button
            type="button"
            onClick={() => setLaunchError(null)}
            className="ml-3 font-mono text-[11px] underline"
          >
            dismiss
          </button>
        </div>
      )}

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        {demos.map((demo) => {
          const isLaunching = launchingId === demo.id;
          const anyLaunching = launchingId !== null;
          return (
            <div
              key={demo.id}
              className="flex flex-col justify-between rounded-md border border-[#E4E4E7] bg-[#F4F4F5]/70 p-4 transition-colors hover:border-[#0891B2]/60"
            >
              <div>
                <div className="flex items-start justify-between gap-2">
                  <h3 className="text-xs font-semibold text-[#18181B]">{demo.title}</h3>
                </div>
                {demo.description && (
                  <p className="mt-1 text-[11.5px] leading-relaxed text-[#52525B]">
                    {demo.description}
                  </p>
                )}

                <div className="mt-2.5 flex flex-wrap items-center gap-1.5 font-mono text-[10.5px] text-[#18181B]">
                  <span className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5">
                    <GitBranch className="h-3 w-3 text-[#52525B]" />
                    {demo.base_branch}
                  </span>
                  {demo.compare_branch && (
                    <span className="inline-flex items-center gap-1 rounded border border-[#0891B2]/30 bg-[#FFFFFF] px-1.5 py-0.5 text-[#0891B2]">
                      <GitCompare className="h-3 w-3" />
                      {demo.compare_branch}
                    </span>
                  )}
                </div>

                {demo.tags.length > 0 && (
                  <div className="mt-2 flex flex-wrap gap-1">
                    {demo.tags.map((tag) => (
                      <span
                        key={tag}
                        className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]"
                      >
                        {tag}
                      </span>
                    ))}
                  </div>
                )}
              </div>

              <div className="mt-3 flex items-center justify-between border-t border-[#E4E4E7] pt-3">
                <span className="truncate font-mono text-[10px] text-[#52525B]">
                  {demo.repo_url.replace("https://github.com/", "")}
                </span>
                <button
                  type="button"
                  disabled={anyLaunching}
                  onClick={() => void handleLaunchDemo(demo)}
                  className="ml-2 inline-flex h-8 shrink-0 items-center gap-1.5 rounded bg-[#0891B2] px-3 text-[11px] font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:cursor-not-allowed disabled:bg-[#E4E4E7] disabled:text-[#52525B]"
                >
                  {isLaunching ? (
                    <>
                      <span className="h-3 w-3 animate-spin rounded-full border-2 border-[#FFFFFF] border-t-transparent" />
                      Launching...
                    </>
                  ) : (
                    <>
                      <Play className="h-3 w-3" />
                      Launch Demo
                    </>
                  )}
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
