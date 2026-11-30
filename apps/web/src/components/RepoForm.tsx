"use client";

import { FormEvent, useState } from "react";
import { GitBranch, GitCompare, Link2, Play, Plus, X } from "lucide-react";
import {
  BranchInfo,
  BranchesResponse,
  SandboxSession,
  getApiHttpBase,
} from "./types";

interface RepoFormProps {
  onSessionCreated: (session: SandboxSession) => void;
  beforeLaunch?: () => Promise<void>;
  compact?: boolean;
}

const SAMPLE_REPOS = [
  {
    label: "express-hello-world",
    url: "https://github.com/render-examples/express-hello-world",
  },
  {
    label: "nodejs-getting-started",
    url: "https://github.com/heroku/nodejs-getting-started",
  },
] as const;

const SAMPLE_REPO = SAMPLE_REPOS[0].url;

export function RepoForm({ onSessionCreated, beforeLaunch, compact = false }: RepoFormProps) {
  const [repoUrl, setRepoUrl] = useState("");
  const [loadedRepoUrl, setLoadedRepoUrl] = useState<string | null>(null);
  const [branches, setBranches] = useState<BranchInfo[]>([]);
  const [baseBranch, setBaseBranch] = useState("");
  const [compareEnabled, setCompareEnabled] = useState(false);
  const [compareBranch, setCompareBranch] = useState("");
  const [showThirdBranch, setShowThirdBranch] = useState(false);
  const [thirdBranch, setThirdBranch] = useState("");
  const [isFetchingBranches, setIsFetchingBranches] = useState(false);
  const [isLaunching, setIsLaunching] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const branchesMatchInput =
    loadedRepoUrl !== null &&
    repoUrl.trim().replace(/\/+$/, "").replace(/\.git$/, "") ===
      loadedRepoUrl.replace(/\/+$/, "").replace(/\.git$/, "");

  async function handleFetchBranches(targetUrl?: string) {
    const candidate = (targetUrl ?? repoUrl).trim();
    if (!candidate) {
      setError("Paste a public GitHub repository URL first.");
      return;
    }

    setError(null);
    setIsFetchingBranches(true);
    try {
      const res = await fetch(`${getApiHttpBase()}/api/repos/branches`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo_url: candidate }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || "Failed to fetch branches from GitHub.");
      }

      const parsed = data as BranchesResponse;
      setBranches(parsed.branches);
      setLoadedRepoUrl(parsed.repo_url);
      setRepoUrl(parsed.repo_url);
      setCompareEnabled(false);
      setShowThirdBranch(false);

      if (parsed.branches.length > 0) {
        const defaultMatch =
          parsed.branches.find((b) => b.name === parsed.default_branch) ??
          parsed.branches[0];
        const secondMatch =
          parsed.branches.find((b) => b.name !== defaultMatch.name) ?? "";
        const thirdMatch =
          parsed.branches.find(
            (b) => b.name !== defaultMatch.name && b.name !== (secondMatch ? secondMatch.name : "")
          ) ?? "";

        setBaseBranch(defaultMatch.name);
        setCompareBranch(secondMatch ? secondMatch.name : "");
        setThirdBranch(thirdMatch ? thirdMatch.name : "");
      } else {
        setBaseBranch("");
        setCompareBranch("");
        setThirdBranch("");
        setError("Repository has no branches available.");
      }
    } catch (err) {
      setBranches([]);
      setBaseBranch("");
      setCompareBranch("");
      setThirdBranch("");
      setCompareEnabled(false);
      setShowThirdBranch(false);
      setLoadedRepoUrl(null);
      setError(err instanceof Error ? err.message : "Failed to fetch repository branches.");
    } finally {
      setIsFetchingBranches(false);
    }
  }

  function handleEnableCompare() {
    const fallbackCompare =
      branches.find((b) => b.name !== baseBranch)?.name ?? baseBranch;
    if (!compareBranch || compareBranch === baseBranch) {
      setCompareBranch(fallbackCompare);
    }
    setCompareEnabled(true);
  }

  function handleDisableCompare() {
    setCompareEnabled(false);
    setShowThirdBranch(false);
    setThirdBranch("");
  }

  async function handleLaunch(e: FormEvent) {
    e.preventDefault();
    if (!branchesMatchInput || !baseBranch) {
      await handleFetchBranches();
      return;
    }

    const chosen: string[] = [baseBranch];
    if (compareEnabled && compareBranch && compareBranch !== baseBranch) {
      chosen.push(compareBranch);
    }
    if (
      compareEnabled &&
      showThirdBranch &&
      thirdBranch &&
      thirdBranch !== baseBranch &&
      thirdBranch !== compareBranch
    ) {
      chosen.push(thirdBranch);
    }

    setError(null);
    setIsLaunching(true);
    try {
      if (beforeLaunch) {
        await beforeLaunch();
      }
      const res = await fetch(`${getApiHttpBase()}/api/sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          repo_url: loadedRepoUrl ?? repoUrl.trim(),
          branches: chosen,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || "Failed to launch sandbox session.");
      }
      onSessionCreated(data as SandboxSession);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create sandbox session.");
      setIsLaunching(false);
    }
  }

  function handleSampleFill(url: string = SAMPLE_REPO) {
    setRepoUrl(url);
    void handleFetchBranches(url);
  }

  function handleClearUrl() {
    setRepoUrl("");
    setBranches([]);
    setBaseBranch("");
    setCompareBranch("");
    setThirdBranch("");
    setCompareEnabled(false);
    setShowThirdBranch(false);
    setLoadedRepoUrl(null);
    setError(null);
  }

  const branchOptionLabel = (branch: BranchInfo) =>
    `${branch.name} (${branch.commit_sha.slice(0, 7)})`;

  const selectedCount =
    1 +
    (compareEnabled && compareBranch && compareBranch !== baseBranch ? 1 : 0) +
    (compareEnabled &&
    showThirdBranch &&
    thirdBranch &&
    thirdBranch !== baseBranch &&
    thirdBranch !== compareBranch
      ? 1
      : 0);

  return (
    <form onSubmit={handleLaunch} className="flex flex-col gap-3">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
        <div className="relative flex flex-1 items-center">
          <Link2 className="pointer-events-none absolute left-3 h-4 w-4 text-[#52525B]" />
          <input
            type="url"
            value={repoUrl}
            onChange={(e) => {
              setRepoUrl(e.target.value);
              if (error) setError(null);
            }}
            onPaste={(e) => {
              const pasted = e.clipboardData.getData("text").trim();
              if (/^https:\/\/github\.com\/[^/\s]+\/[^/\s]+/i.test(pasted)) {
                setTimeout(() => {
                  void handleFetchBranches(pasted);
                }, 0);
              }
            }}
            placeholder="https://github.com/owner/repo (single-service or polyglot)"
            aria-label="Public GitHub repository URL"
            className={`h-10 w-full rounded-md border border-[#E4E4E7] bg-[#FFFFFF] pl-9 font-mono text-xs text-[#18181B] placeholder:text-[#52525B]/60 focus:border-[#0891B2] focus:outline-none focus:ring-1 focus:ring-[#0891B2] ${
              repoUrl ? "pr-28" : "pr-20"
            }`}
          />
          <div className="absolute right-2 flex items-center gap-1">
            {repoUrl && !isLaunching && (
              <button
                type="button"
                onClick={handleClearUrl}
                title="Clear repository URL"
                className="rounded p-1 text-[#52525B] transition-colors hover:bg-[#F4F4F5] hover:text-[#18181B]"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
            <button
              type="button"
              onClick={() => handleSampleFill(SAMPLE_REPO)}
              disabled={isFetchingBranches || isLaunching}
              className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 text-[11px] font-medium text-[#52525B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
            >
              Sample
            </button>
          </div>
        </div>

        <button
          type="button"
          onClick={() => void handleFetchBranches()}
          disabled={isFetchingBranches || !repoUrl.trim()}
          className="inline-flex h-10 items-center justify-center gap-1.5 rounded-md border border-[#E4E4E7] bg-[#F4F4F5] px-4 text-xs font-medium text-[#18181B] transition-colors hover:border-[#52525B]/40 hover:bg-[#E4E4E7]/60 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {isFetchingBranches ? (
            <>
              <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-[#52525B] border-t-transparent" />
              Fetching...
            </>
          ) : (
            "Fetch Branches"
          )}
        </button>
      </div>

      {!compact && (!branchesMatchInput || branches.length === 0) && (
        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[#52525B]">
          <span>Quick try:</span>
          {SAMPLE_REPOS.map((preset) => (
            <button
              key={preset.url}
              type="button"
              onClick={() => handleSampleFill(preset.url)}
              disabled={isFetchingBranches || isLaunching}
              className="rounded border border-[#E4E4E7] bg-[#F4F4F5] px-2 py-0.5 font-mono text-[10.5px] text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
            >
              {preset.label}
            </button>
          ))}
        </div>
      )}

      {branchesMatchInput && branches.length > 0 && (
        <div className="rounded-md border border-[#E4E4E7] bg-[#F4F4F5] p-3">
          <div className={`grid grid-cols-1 gap-3 ${compareEnabled ? "md:grid-cols-2" : ""}`}>
            <div>
              <label className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-[#52525B]">
                <GitBranch className="h-3.5 w-3.5 text-[#52525B]" />
                {compareEnabled ? "Base Branch" : "Branch"}
              </label>
              <select
                value={baseBranch}
                onChange={(e) => setBaseBranch(e.target.value)}
                aria-label={compareEnabled ? "Base branch" : "Branch"}
                className="h-9 w-full rounded-md border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none focus:ring-1 focus:ring-[#0891B2]"
              >
                {branches.map((branch) => (
                  <option key={branch.name} value={branch.name}>
                    {branchOptionLabel(branch)}
                  </option>
                ))}
              </select>
            </div>

            {compareEnabled && (
              <div>
                <div className="mb-1 flex items-center justify-between">
                  <label className="flex items-center gap-1.5 text-[11px] font-medium text-[#52525B]">
                    <GitCompare className="h-3.5 w-3.5 text-[#0891B2]" />
                    Compare Branch
                  </label>
                  <button
                    type="button"
                    onClick={handleDisableCompare}
                    className="inline-flex items-center gap-0.5 text-[10.5px] text-[#52525B] hover:text-[#B91C1C]"
                  >
                    <X className="h-3 w-3" />
                    Remove
                  </button>
                </div>
                <select
                  value={compareBranch}
                  onChange={(e) => setCompareBranch(e.target.value)}
                  aria-label="Compare branch"
                  className="h-9 w-full rounded-md border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none focus:ring-1 focus:ring-[#0891B2]"
                >
                  {branches.map((branch) => (
                    <option key={branch.name} value={branch.name}>
                      {branchOptionLabel(branch)}
                    </option>
                  ))}
                </select>
              </div>
            )}
          </div>

          {compareEnabled && showThirdBranch && (
            <div className="mt-3 flex items-end gap-2">
              <div className="flex-1">
                <label className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-[#52525B]">
                  <GitBranch className="h-3.5 w-3.5 text-[#52525B]" />
                  3rd Branch (Optional)
                </label>
                <select
                  value={thirdBranch}
                  onChange={(e) => setThirdBranch(e.target.value)}
                  aria-label="Third branch"
                  className="h-9 w-full rounded-md border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none focus:ring-1 focus:ring-[#0891B2]"
                >
                  <option value="">None</option>
                  {branches.map((branch) => (
                    <option key={branch.name} value={branch.name}>
                      {branchOptionLabel(branch)}
                    </option>
                  ))}
                </select>
              </div>
              <button
                type="button"
                onClick={() => {
                  setShowThirdBranch(false);
                  setThirdBranch("");
                }}
                title="Remove 3rd branch"
                className="inline-flex h-9 items-center justify-center rounded-md border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[#52525B] hover:border-[#DC2626]/40 hover:text-[#B91C1C]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          )}

          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-[#E4E4E7] pt-3">
            <div className="flex items-center gap-2">
              {!compareEnabled && branches.length >= 2 && (
                <button
                  type="button"
                  onClick={handleEnableCompare}
                  className="inline-flex h-8 items-center gap-1.5 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#52525B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
                >
                  <GitCompare className="h-3.5 w-3.5 text-[#0891B2]" />
                  Compare with another branch
                </button>
              )}

              {compareEnabled && !showThirdBranch && branches.length >= 3 && (
                <button
                  type="button"
                  onClick={() => setShowThirdBranch(true)}
                  className="inline-flex h-8 items-center gap-1 rounded border border-[#E4E4E7] bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#52525B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2]"
                >
                  <Plus className="h-3.5 w-3.5" />
                  Add 3rd Branch
                </button>
              )}

              {branches.length === 1 && (
                <span className="text-[11px] text-[#52525B]">
                  Single-branch repository · launches isolated sandbox.
                </span>
              )}
            </div>

            <button
              type="submit"
              disabled={!baseBranch || isLaunching}
              className="inline-flex h-9 items-center justify-center gap-2 rounded-md bg-[#0891B2] px-4 text-xs font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:cursor-not-allowed disabled:bg-[#E4E4E7] disabled:text-[#52525B]"
            >
              {isLaunching ? (
                <>
                  <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-[#FFFFFF] border-t-transparent" />
                  Launching Sandbox...
                </>
              ) : selectedCount > 1 ? (
                <>
                  <GitCompare className="h-3.5 w-3.5" />
                  {selectedCount === 2 ? "Launch Sandbox & Compare" : `Launch ${selectedCount} Branches`}
                </>
              ) : (
                <>
                  <Play className="h-3.5 w-3.5" />
                  Launch Sandbox
                </>
              )}
            </button>
          </div>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="flex items-center justify-between rounded-md border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-1.5 text-xs text-[#B91C1C]"
        >
          <span>{error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            className="ml-4 font-mono text-[11px] underline"
          >
            dismiss
          </button>
        </div>
      )}
    </form>
  );
}
