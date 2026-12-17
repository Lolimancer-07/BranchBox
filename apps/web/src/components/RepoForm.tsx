"use client";

import { FormEvent, useMemo, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  GitBranch,
  GitCompare,
  KeyRound,
  Link2,
  Play,
  Plus,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  X,
} from "lucide-react";
import { apiFetch } from "../lib/auth-client";
import { createGitProject, getGitHubLoginUrl } from "../lib/projects-client";
import { FolderDropzone } from "./FolderDropzone";
import ManualDeployConfigForm from "./ManualDeployConfigForm";
import {
  createEmptyManualDraft,
  manualDraftToConfig,
  manualDraftToSessionOverrides,
  validateManualDeployDraft,
  type ManualDeployConfigDraft,
} from "./ManualDeployPresets";
import {
  BranchInfo,
  BranchesResponse,
  CompatibilityReport,
  ProjectResponse,
  SandboxSession,
  readApiJson,
} from "./types";

interface RepoFormProps {
  onSessionCreated: (session: SandboxSession) => void;
  beforeLaunch?: () => Promise<void>;
  compact?: boolean;
  isGitHubSignedIn?: boolean;
  githubOAuthEnabled?: boolean;
  defaultWorkspaceMode?: "ephemeral" | "persistent";
  lockWorkspaceMode?: boolean;
  onProjectCreated?: (project: ProjectResponse) => void;
}

export function RepoForm({
  onSessionCreated,
  beforeLaunch,
  compact = false,
  isGitHubSignedIn = false,
  githubOAuthEnabled = false,
  defaultWorkspaceMode = "ephemeral",
  lockWorkspaceMode = false,
  onProjectCreated,
}: RepoFormProps) {
  const [workspaceMode, setWorkspaceMode] = useState<"ephemeral" | "persistent">(
    defaultWorkspaceMode === "persistent" && (isGitHubSignedIn || lockWorkspaceMode)
      ? "persistent"
      : "ephemeral"
  );
  const [repoUrl, setRepoUrl] = useState("");
  const [loadedRepoUrl, setLoadedRepoUrl] = useState<string | null>(null);
  const [branches, setBranches] = useState<BranchInfo[]>([]);
  const [baseBranch, setBaseBranch] = useState("");
  const [compareEnabled, setCompareEnabled] = useState(false);
  const [compareBranch, setCompareBranch] = useState("");
  const [showThirdBranch, setShowThirdBranch] = useState(false);
  const [thirdBranch, setThirdBranch] = useState("");
  const [isFetchingBranches, setIsFetchingBranches] = useState(false);
  const [isInspecting, setIsInspecting] = useState(false);
  const [inspectReport, setInspectReport] = useState<CompatibilityReport | null>(null);
  const [confirmTierC, setConfirmTierC] = useState(false);
  const [showTokenInput, setShowTokenInput] = useState(false);
  const [gitToken, setGitToken] = useState("");
  const [showOverrides, setShowOverrides] = useState(false);
  const [manualDraft, setManualDraft] = useState<ManualDeployConfigDraft>(() =>
    createEmptyManualDraft({
      runtime: "node20",
      branch: "main",
      source_mode: "git",
      root_directory: ".",
      install_command: "npm ci || npm install",
      build_command: "",
      start_command: "npm run dev || npm start",
      app_port: 3000,
      healthcheck_path: "/",
    })
  );
  const [isLaunching, setIsLaunching] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const branchesMatchInput =
    loadedRepoUrl !== null &&
    repoUrl.trim().replace(/\/+$/, "").replace(/\.git$/, "") ===
      loadedRepoUrl.replace(/\/+$/, "").replace(/\.git$/, "");

  const manualValidationError = useMemo(
    () => validateManualDeployDraft(manualDraft),
    [manualDraft]
  );

  function buildAuthHeaders(includeJson = true): Record<string, string> {
    const headers: Record<string, string> = {};
    if (includeJson) {
      headers["Content-Type"] = "application/json";
    }
    const trimmed = gitToken.trim();
    if (trimmed) {
      headers["X-Git-Token"] = trimmed;
    }
    return headers;
  }

  async function handleFetchBranches(targetUrl?: string) {
    const candidate = (targetUrl ?? repoUrl).trim();
    if (!candidate) {
      setError("Paste a Git repository URL (GitHub, GitLab, Bitbucket, Codeberg) first.");
      return;
    }

    setError(null);
    setInspectReport(null);
    setConfirmTierC(false);
    setIsFetchingBranches(true);
    try {
      const res = await apiFetch("/api/repos/branches", {
        method: "POST",
        headers: buildAuthHeaders(true),
        body: JSON.stringify({ repo_url: candidate }),
      });
      const parsed = await readApiJson<BranchesResponse>(
        res,
        "Failed to fetch branches from repository."
      );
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

  async function handleInspectRepo() {
    const candidate = (loadedRepoUrl ?? repoUrl).trim();
    if (!candidate) {
      setError("Enter a repository URL first.");
      return;
    }
    if (manualValidationError) {
      setError(manualValidationError);
      setShowOverrides(true);
      return;
    }
    const serializedOverrides = manualDraftToSessionOverrides(manualDraft);
    setError(null);
    setIsInspecting(true);
    try {
      const res = await apiFetch("/api/repos/inspect", {
        method: "POST",
        headers: buildAuthHeaders(true),
        body: JSON.stringify({
          repo_url: candidate,
          branch: baseBranch || undefined,
          overrides: serializedOverrides,
        }),
      });
      const report = await readApiJson<CompatibilityReport>(
        res,
        "Failed to inspect repository compatibility."
      );
      setInspectReport(report);
      setConfirmTierC(false);
      if (report.monorepo_apps.length > 0 && !showOverrides) {
        setShowOverrides(true);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to inspect repository.");
    } finally {
      setIsInspecting(false);
    }
  }

  async function handleLaunch(e: FormEvent) {
    e.preventDefault();
    if (!branchesMatchInput || !baseBranch) {
      await handleFetchBranches();
      return;
    }

    if (manualValidationError) {
      setError(manualValidationError);
      setShowOverrides(true);
      return;
    }
    const manualConfig = manualDraftToConfig({
      ...manualDraft,
      branch: baseBranch || manualDraft.branch || "main",
    });
    const serializedOverrides = manualDraftToSessionOverrides({
      ...manualDraft,
      branch: baseBranch || manualDraft.branch || "main",
    });

    if (inspectReport?.tier === "C" && !confirmTierC) {
      setError(
        "Compatibility preflight flagged Tier C warnings/unsupported items. Confirm 'Launch anyway' below to proceed."
      );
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
      if (workspaceMode === "persistent" && onProjectCreated) {
        const project = await createGitProject({
          repoUrl: loadedRepoUrl ?? repoUrl.trim(),
          branch: baseBranch || "main",
          overrides: serializedOverrides,
          deployMode: "manual",
          autoDeployOnPush: false,
          runtime: manualConfig.runtime,
          rootDirectory: manualConfig.root_directory,
          installCommand: manualConfig.install_command ?? undefined,
          buildCommand: manualConfig.build_command ?? undefined,
          startCommand: manualConfig.start_command ?? undefined,
          outputDirectory: manualConfig.output_directory ?? undefined,
          dockerfilePath: manualConfig.dockerfile_path ?? undefined,
          appPort: manualConfig.app_port,
          healthcheckPath: manualConfig.healthcheck_path,
          sourceMode: manualConfig.source_mode,
          manualConfig,
          autoStart: true,
        });
        onProjectCreated(project);
        return;
      }

      const res = await apiFetch("/api/sessions", {
        method: "POST",
        headers: buildAuthHeaders(true),
        body: JSON.stringify({
          repo_url: loadedRepoUrl ?? repoUrl.trim(),
          branches: chosen,
          manual_config: manualConfig,
          overrides: serializedOverrides,
          allow_tier_c: inspectReport?.tier === "C" ? confirmTierC : true,
        }),
      });
      const data = await readApiJson<SandboxSession>(res, "Failed to launch sandbox session.");
      onSessionCreated(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create sandbox session.");
      setIsLaunching(false);
    }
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
    setInspectReport(null);
    setConfirmTierC(false);
    setManualDraft(
      createEmptyManualDraft({
        runtime: "node20",
        branch: "main",
        source_mode: "git",
        root_directory: ".",
        install_command: "npm ci || npm install",
        build_command: "",
        start_command: "npm run dev || npm start",
        app_port: 3000,
        healthcheck_path: "/",
      })
    );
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
    <div className="flex flex-col gap-3">
      {!lockWorkspaceMode && (isGitHubSignedIn || githubOAuthEnabled) && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] px-3 py-2">
          <div className="inline-flex rounded-md border border-[#E5E7EB] bg-white p-0.5 text-xs">
            <button
              type="button"
              onClick={() => setWorkspaceMode("ephemeral")}
              className={`rounded px-2.5 py-1 font-medium transition-colors ${
                workspaceMode === "ephemeral"
                  ? "bg-[#111827] text-white"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              Quick Preview (ephemeral)
            </button>
            <button
              type="button"
              disabled={!isGitHubSignedIn}
              onClick={() => {
                setWorkspaceMode("persistent");
                setCompareEnabled(false);
                setShowThirdBranch(false);
                setThirdBranch("");
              }}
              title={
                isGitHubSignedIn
                  ? "Save workspace files, tmux terminal state, and in-terminal Git config"
                  : "Sign in with GitHub to save persistent workspaces"
              }
              className={`rounded px-2.5 py-1 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                workspaceMode === "persistent"
                  ? "bg-[#0891B2] text-white"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              Persistent Workspace
            </button>
          </div>
          {!isGitHubSignedIn && githubOAuthEnabled ? (
            <a
              href={getGitHubLoginUrl("/")}
              className="text-[11px] font-medium text-[#0891B2] hover:underline"
            >
              Sign in with GitHub to enable persistent workspaces
            </a>
          ) : (
            <span className="text-[11px] text-[#64748B]">
              {workspaceMode === "persistent"
                ? "Saves /workspace files, tmux history & Git push"
                : "Fast isolated sandbox with idle TTL"}
            </span>
          )}
        </div>
      )}

      <form onSubmit={handleLaunch} className="flex flex-col gap-3">
      {/* Unified Command-Bar Input Card */}
      <div className="w-full overflow-hidden rounded-xl border border-[#E5E7EB] bg-[#FFFFFF] transition-colors duration-100 focus-within:border-[#0891B2] focus-within:ring-1 focus-within:ring-[#0891B2]">
        <div className="flex min-h-[52px] items-center gap-3 px-4 py-2">
          <Link2 className="h-4 w-4 shrink-0 text-[#64748B]" />
          <div className="relative flex min-w-0 flex-1 items-center">
            <input
              type="url"
              value={repoUrl}
              onChange={(e) => {
                setRepoUrl(e.target.value);
                if (error) setError(null);
              }}
              onPaste={(e) => {
                const pasted = e.clipboardData.getData("text").trim();
                if (
                  /^https:\/\/(?:github\.com|gitlab\.com|bitbucket\.org|codeberg\.org|gitea\.com)\/[^/\s]+\/[^/\s]+/i.test(
                    pasted
                  )
                ) {
                  setTimeout(() => {
                    void handleFetchBranches(pasted);
                  }, 0);
                }
              }}
              placeholder="https://github.com/owner/repo"
              aria-label="Git repository URL"
              className={`w-full min-w-0 border-0 bg-transparent p-0 font-mono text-[12px] font-medium text-[#111827] placeholder:text-[#64748B] focus:outline-none focus:ring-0 ${
                repoUrl ? "pr-7" : ""
              }`}
            />
            {repoUrl && !isLaunching && (
              <button
                type="button"
                onClick={handleClearUrl}
                aria-label="Clear repository URL"
                title="Clear repository URL"
                className="absolute right-0 rounded p-1 text-[#64748B] transition-colors hover:bg-[#F1F5F9] hover:text-[#111827]"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <button
            type="button"
            onClick={() => void handleFetchBranches()}
            disabled={isFetchingBranches || !repoUrl.trim()}
            className="inline-flex h-9 shrink-0 items-center justify-center gap-1.5 rounded-md bg-[#111827] px-4 text-[13px] font-medium text-[#FFFFFF] transition-colors duration-100 hover:bg-[#0891B2] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] disabled:cursor-not-allowed disabled:opacity-50"
          >
            {isFetchingBranches ? (
              <>
                <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-[#FFFFFF] border-t-transparent" />
                <span>Fetching...</span>
              </>
            ) : (
              <span>Fetch Branches</span>
            )}
          </button>
        </div>

        {/* Slim Attached Utility Footer Strip */}
        <div className="flex min-h-9 flex-wrap items-center justify-between gap-4 border-t border-[#E5E7EB] bg-[#F8FAFC] px-4 py-1.5">
          <span className="font-mono text-[11px] text-[#64748B]">
            Supports GitHub · GitLab · Bitbucket · Codeberg
          </span>

          <div className="flex shrink-0 items-center gap-4">
            <button
              type="button"
              onClick={() => setShowTokenInput((v) => !v)}
              className={`inline-flex items-center gap-1 rounded-sm text-[12px] font-medium transition-colors duration-100 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
                gitToken.trim() || showTokenInput
                  ? "text-[#0E7490]"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <KeyRound className="h-3.5 w-3.5" />
              <span>{gitToken.trim() ? "Token set" : "Private Token"}</span>
            </button>

            <button
              type="button"
              onClick={() => setShowOverrides((v) => !v)}
              className={`inline-flex items-center gap-1 rounded-sm text-[12px] font-medium transition-colors duration-100 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-[#0891B2] ${
                showOverrides || Boolean(manualValidationError)
                  ? "text-[#0E7490]"
                  : "text-[#64748B] hover:text-[#111827]"
              }`}
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
              <span>Manual Config ({manualDraft.runtime})</span>
              {showOverrides ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
            </button>
          </div>
        </div>
      </div>

      {showTokenInput && (
        <div className="rounded-lg border border-[#E5E7EB] bg-[#FFFFFF] p-3 text-xs">
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <label htmlFor="bb-git-token" className="text-[11px] font-medium text-[#111827]">
              In-Memory Git Token (GitHub / GitLab / Bitbucket / Gitea)
            </label>
            {gitToken && (
              <button
                type="button"
                onClick={() => setGitToken("")}
                className="font-mono text-[10px] text-[#64748B] hover:text-[#DC2626]"
              >
                Clear token
              </button>
            )}
          </div>
          <input
            id="bb-git-token"
            type="password"
            autoComplete="off"
            value={gitToken}
            onChange={(e) => setGitToken(e.target.value)}
            placeholder="ghp_... or glpat-... (never persisted or written to images/logs)"
            className="h-8 w-full rounded-md border border-[#E5E7EB] bg-[#F8FAFC] px-2.5 font-mono text-[11px] text-[#111827] placeholder:text-[#64748B] focus:border-[#0891B2] focus:bg-[#FFFFFF] focus:outline-none"
          />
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
              <button
                type="button"
                onClick={() => void handleInspectRepo()}
                disabled={isInspecting || isLaunching || !repoUrl.trim()}
                className="inline-flex h-8 items-center gap-1.5 rounded border border-[#0891B2]/40 bg-[#FFFFFF] px-2.5 text-[11px] font-medium text-[#0891B2] transition-colors hover:bg-[#0891B2]/10 disabled:opacity-50"
              >
                <Sparkles className={`h-3.5 w-3.5 ${isInspecting ? "animate-pulse" : ""}`} />
                <span>{isInspecting ? "Inspecting..." : "Inspect Compatibility"}</span>
              </button>

              {workspaceMode !== "persistent" && !compareEnabled && branches.length >= 2 && (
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
              disabled={!baseBranch || isLaunching || (inspectReport?.tier === "C" && !confirmTierC)}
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
                  {workspaceMode === "persistent"
                    ? "Launch Persistent Workspace"
                    : "Launch Sandbox"}
                </>
              )}
            </button>
          </div>
        </div>
      )}

      {inspectReport && (
        <div
          className={`rounded-md border p-3 text-xs ${
            inspectReport.tier === "A"
              ? "border-[#10B981]/40 bg-[#ECFDF5]/60"
              : inspectReport.tier === "B"
              ? "border-[#F59E0B]/40 bg-[#FFFBEB]"
              : "border-[#DC2626]/40 bg-[#FEF2F2]"
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              {inspectReport.tier === "A" ? (
                <CheckCircle2 className="h-3.5 w-3.5 text-[#059669]" />
              ) : (
                <ShieldAlert
                  className={`h-3.5 w-3.5 ${
                    inspectReport.tier === "B" ? "text-[#D97706]" : "text-[#DC2626]"
                  }`}
                />
              )}
              <span className="font-semibold text-[#18181B]">
                Tier {inspectReport.tier} ·{" "}
                {inspectReport.tier === "A"
                  ? "Ready"
                  : inspectReport.tier === "B"
                  ? "Assisted"
                  : "Needs Overrides"}
              </span>
              <span className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 font-mono text-[10px] text-[#52525B]">
                {inspectReport.provider} · {inspectReport.detected_mode}
              </span>
              {inspectReport.cached && (
                <span className="rounded border border-[#0891B2]/30 bg-[#0891B2]/10 px-1.5 py-0.5 font-mono text-[10px] text-[#0891B2]">
                  cached
                </span>
              )}
            </div>
            <span className="font-mono text-[10.5px] text-[#52525B]">
              est {inspectReport.estimated_cold_build_seconds[0]}-
              {inspectReport.estimated_cold_build_seconds[1]}s cold ·{" "}
              {inspectReport.estimated_warm_build_seconds[0]}-
              {inspectReport.estimated_warm_build_seconds[1]}s warm
            </span>
          </div>

          <div className="mt-2 flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
            {inspectReport.languages.map((lang) => (
              <span
                key={lang}
                className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-1.5 py-0.5 text-[#18181B]"
              >
                {lang}
                {inspectReport.runtime_versions[lang]
                  ? ` ${inspectReport.runtime_versions[lang]}`
                  : ""}
              </span>
            ))}
            {inspectReport.backing_services.map((svc) => (
              <span
                key={svc}
                className="rounded border border-[#0891B2]/30 bg-[#0891B2]/10 px-1.5 py-0.5 text-[#0891B2]"
              >
                +{svc}
              </span>
            ))}
            {inspectReport.suggested_ports.length > 0 && (
              <span className="text-[#52525B]">
                ports: {inspectReport.suggested_ports.join(", ")}
              </span>
            )}
          </div>

          {inspectReport.missing_env_keys.length > 0 && (
            <div className="mt-2 text-[11px] text-[#92400E]">
              <span className="font-medium">Missing env keys (consider Env Overrides): </span>
              <code className="font-mono text-[10.5px]">
                {inspectReport.missing_env_keys.join(", ")}
              </code>
            </div>
          )}

          {inspectReport.warnings.length > 0 && (
            <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[11px] text-[#92400E]">
              {inspectReport.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          )}

          {inspectReport.unsupported_reasons.length > 0 && (
            <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[11px] text-[#B91C1C]">
              {inspectReport.unsupported_reasons.map((r, i) => (
                <li key={i}>{r}</li>
              ))}
            </ul>
          )}

          {inspectReport.tier === "C" && (
            <label className="mt-2.5 flex cursor-pointer items-center gap-2 rounded border border-[#DC2626]/30 bg-[#FFFFFF] px-2.5 py-1.5 text-[11px] font-medium text-[#B91C1C]">
              <input
                type="checkbox"
                checked={confirmTierC}
                onChange={(e) => setConfirmTierC(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-[#DC2626] text-[#B91C1C]"
              />
              <span>Launch anyway with current configuration</span>
            </label>
          )}
        </div>
      )}

      {showOverrides && (
        <ManualDeployConfigForm
          title="Sandbox Manual Configuration"
          value={manualDraft}
          onChange={setManualDraft}
          showBranch={false}
          showSourceMode={false}
          showEnvVars={true}
          compact={compact}
          validationError={manualValidationError}
        />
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

      <div className="flex items-center gap-3 py-0.5" aria-hidden="true">
        <div className="h-px flex-1 bg-[#E5E7EB]" />
        <span className="font-mono text-[10.5px] text-[#64748B]">
          or run a local folder without Git
        </span>
        <div className="h-px flex-1 bg-[#E5E7EB]" />
      </div>

      <FolderDropzone
        onSessionCreated={onSessionCreated}
        beforeLaunch={beforeLaunch}
        compact={compact}
        workspaceMode={workspaceMode}
        onProjectCreated={onProjectCreated}
      />
    </div>
  );
}
