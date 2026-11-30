"use client";

import { useEffect, useState } from "react";
import { Clock, Lock, Plus, Shield, ShieldAlert, WifiOff } from "lucide-react";
import { SecurityPosture, SessionAggregateStatus } from "./types";

interface SecurityGovernanceBarProps {
  sessionStatus: SessionAggregateStatus;
  expiresAt: string;
  maxExpiresAt?: string | null;
  extendedCount?: number;
  posture?: SecurityPosture | null;
  onExtendSession: () => Promise<void>;
}

function formatRemaining(targetIso: string | null | undefined, nowMs: number): string {
  if (!targetIso) return "--:--";
  const targetMs = Date.parse(targetIso);
  if (Number.isNaN(targetMs)) return "--:--";
  const diffSec = Math.max(0, Math.floor((targetMs - nowMs) / 1000));
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function SecurityGovernanceBar({
  sessionStatus,
  expiresAt,
  maxExpiresAt,
  extendedCount = 0,
  posture,
  onExtendSession,
}: SecurityGovernanceBarProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [isExtending, setIsExtending] = useState(false);

  useEffect(() => {
    const timer = setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => clearInterval(timer);
  }, []);

  const runtimeLabel = posture?.runtime ?? "runsc";
  const isGvisor = runtimeLabel === "runsc";
  const idleCountdown = formatRemaining(expiresAt, nowMs);
  const maxCountdown = formatRemaining(maxExpiresAt, nowMs);
  const atMaxCap =
    Boolean(expiresAt && maxExpiresAt) &&
    Math.abs(Date.parse(expiresAt) - Date.parse(maxExpiresAt || "")) < 15_000;
  const isStopped = sessionStatus === "stopped";

  const handleExtend = async () => {
    setIsExtending(true);
    try {
      await onExtendSession();
    } finally {
      setIsExtending(false);
    }
  };

  return (
    <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-1 text-[11px]">
      <div className="flex flex-wrap items-center gap-1.5">
        <span
          className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 font-mono text-[10.5px] font-medium ${
            isGvisor
              ? "border-[#0891B2]/40 bg-[#FFFFFF] text-[#0891B2]"
              : "border-[#D97706]/40 bg-[#FFFFFF] text-[#B45309]"
          }`}
          title={
            isGvisor
              ? "User-space gVisor kernel runtime (systrap platform)"
              : "Non-gVisor fallback runtime"
          }
        >
          {isGvisor ? (
            <Shield className="h-3 w-3 shrink-0" />
          ) : (
            <ShieldAlert className="h-3 w-3 shrink-0" />
          )}
          <span>{isGvisor ? "gVisor runsc" : `Runtime: ${runtimeLabel}`}</span>
        </span>

        <span
          className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[10.5px] text-[#18181B]"
          title="Isolated Docker bridge network created with internal=true; outbound internet & control-plane egress blocked"
        >
          <WifiOff className="h-3 w-3 text-[#0891B2]" />
          <span>Egress Blocked (internal)</span>
        </span>

        <span
          className="inline-flex items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[10.5px] text-[#18181B]"
          title="Read-only root filesystem with bounded tmpfs mounts & dropped capabilities"
        >
          <Lock className="h-3 w-3 text-[#52525B]" />
          <span>RO Rootfs · cap_drop=ALL</span>
        </span>

        {posture && (
          <span className="hidden rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[10px] text-[#52525B] md:inline">
            mem={posture.mem_limit} · swap=0 · pids={posture.pids_limit}
          </span>
        )}
      </div>

      <div className="flex items-center gap-2">
        <div
          className="inline-flex items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 py-0.5 font-mono text-[10.5px] text-[#18181B]"
          title="Activity-aware idle expiration timer and 60m hard max ceiling"
        >
          <Clock className="h-3 w-3 text-[#0891B2]" />
          <span className="text-[#52525B]">Idle TTL:</span>
          <span className="font-semibold text-[#18181B]">{isStopped ? "00:00" : idleCountdown}</span>
          {maxExpiresAt && (
            <span className="hidden text-[#52525B] sm:inline">(max {maxCountdown})</span>
          )}
          {extendedCount > 0 && (
            <span className="text-[#0891B2]">+{extendedCount}</span>
          )}
        </div>

        <button
          type="button"
          onClick={() => void handleExtend()}
          disabled={isStopped || isExtending || atMaxCap}
          title={
            atMaxCap
              ? "Session has reached the 60m maximum lifetime ceiling"
              : "Extend idle sandbox TTL by +15 minutes"
          }
          className="inline-flex h-6 items-center gap-1 rounded border border-[#0891B2] bg-[#FFFFFF] px-2 font-mono text-[10.5px] font-medium text-[#0891B2] transition-colors hover:bg-[#0891B2] hover:text-[#FFFFFF] disabled:cursor-not-allowed disabled:border-[#E4E4E7] disabled:bg-[#F4F4F5] disabled:text-[#52525B]/50"
        >
          <Plus className="h-3 w-3" />
          <span>{isExtending ? "Extending..." : "Extend +15m"}</span>
        </button>
      </div>
    </div>
  );
}
