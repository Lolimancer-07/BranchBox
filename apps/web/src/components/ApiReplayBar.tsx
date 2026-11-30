"use client";

import { FormEvent, useState } from "react";
import { Braces, Send } from "lucide-react";
import { ReplayRequestPayload, RuntimeDeltaEvent, getApiHttpBase } from "./types";

interface ApiReplayBarProps {
  sessionId: string;
  hasSecondaryApi?: boolean;
  disabled?: boolean;
  onReplayComplete: (delta: RuntimeDeltaEvent) => void;
}

export function ApiReplayBar({
  sessionId,
  hasSecondaryApi = false,
  disabled = false,
  onReplayComplete,
}: ApiReplayBarProps) {
  const [method, setMethod] = useState<ReplayRequestPayload["method"]>("GET");
  const [path, setPath] = useState("/");
  const [target, setTarget] = useState<"primary" | "api">("primary");
  const [showBody, setShowBody] = useState(false);
  const [bodyText, setBodyText] = useState("{\n  \n}");
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);

    let parsedBody: unknown = null;
    if (showBody && method !== "GET" && method !== "HEAD") {
      const trimmed = bodyText.trim();
      if (trimmed) {
        try {
          parsedBody = JSON.parse(trimmed);
        } catch {
          setError("Request body must be valid JSON.");
          return;
        }
      }
    }

    setIsSending(true);
    try {
      const payload: ReplayRequestPayload = {
        method,
        path: path.trim() || "/",
        headers: {},
        body: parsedBody,
        target,
      };
      const res = await fetch(`${getApiHttpBase()}/api/sessions/${sessionId}/replay`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || "Replay request failed.");
      }
      onReplayComplete(data as RuntimeDeltaEvent);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to replay request.");
    } finally {
      setIsSending(false);
    }
  }

  return (
    <form
      onSubmit={handleSubmit}
      className="flex flex-col gap-2 border-b border-[#E4E4E7] bg-[#F4F4F5] px-3 py-2"
    >
      <div className="flex flex-wrap items-center gap-2">
        <select
          value={method}
          onChange={(e) => {
            const next = e.target.value as ReplayRequestPayload["method"];
            setMethod(next);
            if ((next === "POST" || next === "PUT" || next === "PATCH") && !showBody) {
              setShowBody(true);
            }
          }}
          aria-label="HTTP method"
          className="h-8 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-xs font-medium text-[#18181B] focus:border-[#0891B2] focus:outline-none"
        >
          <option value="GET">GET</option>
          <option value="POST">POST</option>
          <option value="PUT">PUT</option>
          <option value="PATCH">PATCH</option>
          <option value="DELETE">DELETE</option>
        </select>

        {hasSecondaryApi && (
          <select
            value={target}
            onChange={(e) => setTarget(e.target.value as "primary" | "api")}
            aria-label="Target port"
            className="h-8 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none"
          >
            <option value="primary">Primary Web</option>
            <option value="api">Secondary API</option>
          </select>
        )}

        <input
          type="text"
          value={path}
          onChange={(e) => {
            setPath(e.target.value);
            if (error) setError(null);
          }}
          placeholder="/api/status?verbose=true"
          aria-label="Request path"
          className="h-8 min-w-[200px] flex-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 font-mono text-xs text-[#18181B] placeholder:text-[#52525B]/60 focus:border-[#0891B2] focus:outline-none"
        />

        <button
          type="button"
          onClick={() => setShowBody((v) => !v)}
          title="Toggle JSON body"
          className={`inline-flex h-8 items-center gap-1 rounded border px-2.5 font-mono text-[11px] transition-colors ${
            showBody
              ? "border-[#0891B2] bg-[#FFFFFF] text-[#0891B2]"
              : "border-[#E4E4E7] bg-[#FFFFFF] text-[#52525B] hover:text-[#18181B]"
          }`}
        >
          <Braces className="h-3.5 w-3.5" />
          <span>Body</span>
        </button>

        <button
          type="submit"
          disabled={disabled || isSending}
          className="inline-flex h-8 items-center gap-1.5 rounded bg-[#0891B2] px-3 text-xs font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:cursor-not-allowed disabled:bg-[#E4E4E7] disabled:text-[#52525B]"
        >
          <Send className="h-3 w-3" />
          <span>{isSending ? "Sending..." : "Send to Both Branches"}</span>
        </button>
      </div>

      {showBody && (
        <textarea
          value={bodyText}
          onChange={(e) => setBodyText(e.target.value)}
          rows={3}
          placeholder='{"key": "value"}'
          aria-label="JSON request body"
          className="w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] p-2 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none"
        />
      )}

      {error && (
        <div className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-2.5 py-1 text-[11px] text-[#B91C1C]">
          {error}
        </div>
      )}
    </form>
  );
}
