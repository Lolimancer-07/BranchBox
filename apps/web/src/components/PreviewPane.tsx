"use client";

import { useState } from "react";
import { SessionData, SessionStatus, statusBadgeStyle } from "./types";
import { mark, measure } from "../lib/perf";

interface PreviewPaneProps {
  session: SessionData | null;
  isDestroying: boolean;
  onDestroy: () => void;
}

const PIPELINE_STAGES: { key: SessionStatus; label: string }[] = [
  { key: "queued", label: "Queued" },
  { key: "cloning", label: "Shallow Clone" },
  { key: "building", label: "Nixpacks Build" },
  { key: "starting", label: "Container & Route" },
];

export function PreviewPane({ session, isDestroying, onDestroy }: PreviewPaneProps) {
  const [reloadNonce, setReloadNonce] = useState(0);

  if (!session) {
    return (
      <main className="flex flex-1 flex-col items-center justify-center bg-[#F4F4F5] p-6">
        <div className="w-full max-w-lg rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6">
          <div className="mb-3 flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-[#0891B2]" />
            <h2 className="text-sm font-semibold text-[#18181B]">
              Single-Branch Live Runner
            </h2>
          </div>
          <p className="text-xs leading-relaxed text-[#52525B]">
            Paste any public single-service Python or Node.js GitHub repository URL above,
            pick a branch, and launch an isolated Docker container routed dynamically through
            Traefik on <code className="rounded bg-[#F4F4F5] px-1 py-0.5 font-mono text-[11px] text-[#18181B]">*.localtest.me</code>.
          </p>
          <div className="mt-4 grid grid-cols-1 gap-2 border-t border-[#E4E4E7] pt-4 text-[11px] text-[#52525B] sm:grid-cols-3">
            <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2.5">
              <div className="font-mono font-medium text-[#18181B]">1. Ephemeral FS</div>
              <div className="mt-0.5">Clones under /tmp outside Btrfs snapshots</div>
            </div>
            <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2.5">
              <div className="font-mono font-medium text-[#18181B]">2. Resource Caps</div>
              <div className="mt-0.5">512 MB–3 GB RAM · 1–2 vCPU · 256–512 PIDs</div>
            </div>
            <div className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2.5">
              <div className="font-mono font-medium text-[#18181B]">3. Zero Host Ports</div>
              <div className="mt-0.5">Bridged exclusively over branchbox-net</div>
            </div>
          </div>
        </div>
      </main>
    );
  }

  const isRunning = session.status === "running";
  const isFailed = session.status === "failed";
  const isStopped = session.status === "stopped";
  const isBuilding = !isRunning && !isFailed && !isStopped;
  const activeStageIdx = PIPELINE_STAGES.findIndex((s) => s.key === session.status);

  return (
    <main className="flex min-h-0 flex-1 flex-col bg-[#F4F4F5]">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#FFFFFF] px-4 py-2">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          <span
            className={`rounded border px-2 py-0.5 font-mono text-[11px] font-medium uppercase ${statusBadgeStyle(
              session.status
            )}`}
          >
            {session.status}
          </span>
          <span className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 font-mono text-[11px] text-[#18181B]">
            {session.branch}
          </span>
          {session.commit_sha && (
            <span className="font-mono text-[11px] text-[#52525B]">
              @{session.commit_sha.slice(0, 7)}
            </span>
          )}
          <div className="flex min-w-0 flex-1 items-center rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2.5 py-1 font-mono text-xs text-[#18181B]">
            <span className="truncate">{session.preview_url}</span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <a
            href={session.preview_url}
            target="_blank"
            rel="noopener noreferrer"
            aria-disabled={!isRunning}
            onClick={(e) => {
              if (!isRunning) e.preventDefault();
            }}
            className={`inline-flex h-8 items-center gap-1.5 rounded border px-3 text-xs font-medium transition-colors ${
              isRunning
                ? "border-[#E4E4E7] bg-[#FFFFFF] text-[#18181B] hover:border-[#0891B2] hover:text-[#0891B2]"
                : "cursor-not-allowed border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]/50"
            }`}
          >
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path
                d="M9.5 2.5H13.5V6.5M13.5 2.5L7.5 8.5M6.5 4H3.5A1 1 0 002.5 5v7.5a1 1 0 001 1H11a1 1 0 001-1V9.5"
                stroke="currentColor"
                strokeWidth="1.4"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            Open External
          </a>

          <button
            type="button"
            onClick={() => setReloadNonce((n) => n + 1)}
            disabled={!isRunning}
            className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 text-xs font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:cursor-not-allowed disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
          >
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path
                d="M13.5 8a5.5 5.5 0 11-1.4-3.65M13.5 2.5v2.75H10.75"
                stroke="currentColor"
                strokeWidth="1.4"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            Reload Frame
          </button>

          <button
            type="button"
            onClick={onDestroy}
            disabled={isDestroying || isStopped}
            className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 text-xs font-medium text-[#B91C1C] transition-colors hover:border-[#DC2626] hover:bg-[#FEF2F2] disabled:cursor-not-allowed disabled:border-[#E4E4E7] disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
          >
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <rect x="4" y="4" width="8" height="8" rx="1" stroke="currentColor" strokeWidth="1.4" />
            </svg>
            {isDestroying ? "Stopping..." : "Stop & Destroy Sandbox"}
          </button>
        </div>
      </div>

      <div className="relative flex min-h-0 flex-1 flex-col">
        {isRunning ? (
          <div className="flex min-h-0 flex-1 flex-col">
            <iframe
              key={`${session.session_id}-${reloadNonce}`}
              src={session.preview_url}
              title={`BranchBox Preview ${session.slug}`}
              sandbox="allow-scripts allow-same-origin allow-forms"
              referrerPolicy="no-referrer"
              onLoad={() => {
                mark("preview-iframe-load");
                measure("preview-iframe-load", "workspace-mount");
              }}
              className="h-full w-full flex-1 border-0 bg-[#FFFFFF]"
            />
            <div className="flex items-center justify-between border-t border-[#E4E4E7] bg-[#FFFFFF] px-4 py-1 text-[11px] text-[#52525B]">
              <span>
                Sandbox <code className="font-mono text-[#18181B]">{session.slug}</code> routed via Traefik
              </span>
              <span>
                If an app blocks iframe embedding, use <strong>Open External</strong>.
              </span>
            </div>
          </div>
        ) : isBuilding ? (
          <div className="flex flex-1 items-center justify-center p-6">
            <div className="w-full max-w-md rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6">
              <div className="mb-4 flex items-center justify-between">
                <h3 className="text-sm font-semibold text-[#18181B]">
                  Provisioning Sandbox
                </h3>
                <span className="font-mono text-xs text-[#0891B2]">
                  {session.session_id}
                </span>
              </div>

              <div className="space-y-2.5">
                {PIPELINE_STAGES.map((stage, idx) => {
                  const completed = activeStageIdx > idx;
                  const current = activeStageIdx === idx;
                  return (
                    <div
                      key={stage.key}
                      className={`flex items-center justify-between rounded border px-3 py-2 text-xs ${
                        current
                          ? "border-[#0891B2] bg-[#0891B2]/5 text-[#18181B]"
                          : completed
                          ? "border-[#E4E4E7] bg-[#F4F4F5] text-[#18181B]"
                          : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B]"
                      }`}
                    >
                      <div className="flex items-center gap-2.5">
                        {current ? (
                          <span className="h-3 w-3 animate-spin rounded-full border-2 border-[#0891B2] border-t-transparent" />
                        ) : completed ? (
                          <span className="h-2.5 w-2.5 rounded-full bg-[#0891B2]" />
                        ) : (
                          <span className="h-2.5 w-2.5 rounded-full border border-[#52525B]/40" />
                        )}
                        <span className="font-medium">{stage.label}</span>
                      </div>
                      <span className="font-mono text-[10px] uppercase text-[#52525B]">
                        {current ? "active" : completed ? "done" : "pending"}
                      </span>
                    </div>
                  );
                })}
              </div>

              <p className="mt-4 font-mono text-[11px] text-[#52525B]">
                Target route: {session.preview_url}
              </p>
            </div>
          </div>
        ) : isFailed ? (
          <div className="flex flex-1 items-center justify-center p-6">
            <div className="w-full max-w-lg rounded-lg border border-[#DC2626]/30 bg-[#FFFFFF] p-6">
              <div className="mb-2 flex items-center gap-2">
                <span className="h-2 w-2 rounded-full bg-[#DC2626]" />
                <h3 className="text-sm font-semibold text-[#B91C1C]">
                  Sandbox Build or Startup Failed
                </h3>
              </div>
              <p className="rounded border border-[#E4E4E7] bg-[#F4F4F5] p-3 font-mono text-xs text-[#18181B]">
                {session.error || "Check the build log drawer for details."}
              </p>
              <p className="mt-3 text-xs text-[#52525B]">
                Review the full Nixpacks &amp; container output in the log drawer, then destroy this session or launch another branch.
              </p>
            </div>
          </div>
        ) : (
          <div className="flex flex-1 items-center justify-center p-6">
            <div className="w-full max-w-md rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6 text-center">
              <h3 className="text-sm font-semibold text-[#18181B]">Sandbox Stopped</h3>
              <p className="mt-1.5 text-xs text-[#52525B]">
                {session.error ||
                  "The isolated container, built image, and temporary clone directory have been destroyed."}
              </p>
            </div>
          </div>
        )}
      </div>
    </main>
  );
}
