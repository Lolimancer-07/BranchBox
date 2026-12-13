"use client";

import { useEffect, useMemo, useState } from "react";
import { Check, Copy, KeyRound, Plus, Trash2, X } from "lucide-react";

import type { ApiTokenItem } from "./types";
import { getApiHttpBase } from "./types";
import { copyTextToClipboard } from "../lib/clipboard";
import {
  createApiToken,
  listApiTokens,
  revokeApiToken,
} from "../lib/projects-client";

interface McpConnectModalProps {
  open: boolean;
  onClose: () => void;
}

function resolveMcpEndpointUrl(): string {
  const apiBase = getApiHttpBase();
  if (apiBase && (apiBase.startsWith("https://") || apiBase.startsWith("http://"))) {
    return `${apiBase.replace(/\/+$/, "")}/mcp`;
  }
  if (typeof window !== "undefined" && window.location?.origin) {
    return `${window.location.origin}/mcp`;
  }
  return "https://branchbox.rocks/mcp";
}

function formatShortDate(iso?: string | null): string {
  if (!iso) return "Never used";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

export default function McpConnectModal({ open, onClose }: McpConnectModalProps) {
  const [tokens, setTokens] = useState<ApiTokenItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [tokenName, setTokenName] = useState("Cursor / AI Agent");
  const [createdPlaintext, setCreatedPlaintext] = useState<string | null>(null);
  const [copiedToken, setCopiedToken] = useState(false);
  const [copiedConfig, setCopiedConfig] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const mcpUrl = useMemo(() => resolveMcpEndpointUrl(), []);
  const mcpConfigJson = useMemo(
    () =>
      JSON.stringify(
        {
          mcpServers: {
            branchbox: {
              url: mcpUrl,
              headers: {
                Authorization: `Bearer ${createdPlaintext || "YOUR_BRANCHBOX_PAT"}`,
              },
            },
          },
        },
        null,
        2
      ),
    [createdPlaintext, mcpUrl]
  );

  useEffect(() => {
    if (!open) return;
    let active = true;
    listApiTokens()
      .then((res) => {
        if (active) {
          setTokens(res.items);
          setError(null);
        }
      })
      .catch((err) => {
        if (active) {
          setError(
            err instanceof Error ? err.message : "Failed to load API tokens."
          );
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        onClose();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  async function handleCreateToken(e: React.FormEvent) {
    e.preventDefault();
    const cleanName = tokenName.trim();
    if (!cleanName || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await createApiToken(cleanName);
      setCreatedPlaintext(res.token);
      setTokens((prev) => [res.item, ...prev.filter((t) => t.id !== res.item.id)]);
      setCopiedToken(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create API token.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRevoke(tokenId: string) {
    if (revokingId) return;
    setRevokingId(tokenId);
    setError(null);
    try {
      const res = await revokeApiToken(tokenId);
      setTokens(res.items);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to revoke API token.");
    } finally {
      setRevokingId(null);
    }
  }

  async function handleCopyToken() {
    if (!createdPlaintext) return;
    await copyTextToClipboard(createdPlaintext);
    setCopiedToken(true);
    setTimeout(() => setCopiedToken(false), 1800);
  }

  async function handleCopyConfig() {
    await copyTextToClipboard(mcpConfigJson);
    setCopiedConfig(true);
    setTimeout(() => setCopiedConfig(false), 1800);
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="mcp-connect-title"
        className="w-full max-w-xl rounded-lg border border-[#E5E7EB] bg-white shadow-sm"
      >
        <div className="flex items-start justify-between border-b border-[#E5E7EB] px-5 py-4">
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#ECFEFF] text-[#0891B2]">
              <KeyRound className="h-4 w-4" />
            </span>
            <div>
              <h2
                id="mcp-connect-title"
                className="text-sm font-semibold text-[#111827]"
              >
                Connect AI Agent (MCP)
              </h2>
              <p className="mt-0.5 text-xs text-[#64748B]">
                Authenticate Cursor, Claude Desktop, or Antigravity against BranchBox deployments.
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Close MCP modal"
            onClick={onClose}
            className="rounded-md p-1 text-[#64748B] hover:bg-[#F8FAFC] hover:text-[#111827]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="max-h-[75vh] overflow-y-auto px-5 py-4 space-y-4">
          {error && (
            <div className="rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
              {error}
            </div>
          )}

          {/* Create PAT */}
          <form onSubmit={handleCreateToken} className="space-y-2">
            <label
              htmlFor="mcp-token-name"
              className="block text-xs font-medium text-[#111827]"
            >
              Create Personal Access Token
            </label>
            <div className="flex items-center gap-2">
              <input
                id="mcp-token-name"
                type="text"
                value={tokenName}
                onChange={(e) => setTokenName(e.target.value)}
                maxLength={128}
                placeholder="e.g. Cursor IDE"
                className="h-8 flex-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
              />
              <button
                type="submit"
                disabled={submitting || !tokenName.trim()}
                className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937] disabled:opacity-50"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>{submitting ? "Creating..." : "Generate Token"}</span>
              </button>
            </div>
          </form>

          {createdPlaintext && (
            <div className="rounded-md border border-[#A5F3FC] bg-[#ECFEFF] p-3 space-y-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-[#0E7490]">
                  Token created — copy it now (shown only once)
                </span>
                <button
                  type="button"
                  onClick={() => void handleCopyToken()}
                  className="inline-flex h-6 items-center gap-1 rounded border border-[#A5F3FC] bg-white px-2 text-[11px] font-medium text-[#0E7490] hover:bg-[#F8FAFC]"
                >
                  {copiedToken ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
                  <span>{copiedToken ? "Copied" : "Copy Token"}</span>
                </button>
              </div>
              <code className="block break-all rounded border border-[#A5F3FC] bg-white px-2.5 py-1.5 font-mono text-[11px] text-[#111827]">
                {createdPlaintext}
              </code>
            </div>
          )}

          {/* MCP Client Config Snippet */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-[#111827]">
                MCP Client Configuration
              </span>
              <button
                type="button"
                onClick={() => void handleCopyConfig()}
                className="inline-flex h-6 items-center gap-1 rounded border border-[#E5E7EB] bg-white px-2 text-[11px] font-medium text-[#111827] hover:bg-[#F8FAFC]"
              >
                {copiedConfig ? <Check className="h-3 w-3 text-[#0891B2]" /> : <Copy className="h-3 w-3 text-[#64748B]" />}
                <span>{copiedConfig ? "Copied JSON" : "Copy JSON"}</span>
              </button>
            </div>
            <pre className="overflow-x-auto rounded-md border border-[#E5E7EB] bg-[#F8FAFC] p-3 font-mono text-[11px] leading-relaxed text-[#111827]">
              {mcpConfigJson}
            </pre>
          </div>

          {/* Active Tokens */}
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-[#111827]">
                Active Tokens ({tokens.length})
              </span>
              {loading && (
                <span className="text-[11px] text-[#64748B]">Loading...</span>
              )}
            </div>
            {tokens.length === 0 && !loading ? (
              <p className="rounded-md border border-dashed border-[#E5E7EB] bg-[#F8FAFC] px-3 py-3 text-center text-xs text-[#64748B]">
                No personal access tokens yet. Generate one above to connect your IDE.
              </p>
            ) : (
              <ul className="divide-y divide-[#E5E7EB] rounded-md border border-[#E5E7EB] bg-white">
                {tokens.map((tok) => (
                  <li
                    key={tok.id}
                    className="flex items-center justify-between gap-3 px-3 py-2"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-xs font-medium text-[#111827]">
                          {tok.name}
                        </span>
                        <span className="rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 font-mono text-[10px] text-[#64748B]">
                          {tok.prefix}...
                        </span>
                      </div>
                      <p className="mt-0.5 text-[11px] text-[#64748B]">
                        Created {formatShortDate(tok.created_at)} · Last used{" "}
                        {formatShortDate(tok.last_used_at)}
                      </p>
                    </div>
                    <button
                      type="button"
                      disabled={revokingId === tok.id}
                      onClick={() => void handleRevoke(tok.id)}
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2 text-[11px] font-medium text-[#64748B] hover:border-[#FCA5A5] hover:text-[#DC2626] disabled:opacity-50"
                    >
                      <Trash2 className="h-3 w-3" />
                      <span>{revokingId === tok.id ? "Revoking..." : "Revoke"}</span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
