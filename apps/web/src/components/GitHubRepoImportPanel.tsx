"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowRight,
  Code2,
  ExternalLink,
  FolderGit2,
  GitBranch,
  Lock,
  Plus,
  RefreshCw,
  Search,
} from "lucide-react";

import {
  createGitProject,
  getGitHubLoginUrl,
  listGitHubRepos,
  wakeProject,
} from "../lib/projects-client";
import type { GitHubRepoItem, ProjectResponse } from "./types";

interface GitHubRepoImportPanelProps {
  enabled: boolean;
  existingProjects?: ProjectResponse[];
  initialRepos?: GitHubRepoItem[];
  initialInstallUrl?: string;
  onProjectOpened?: (project: ProjectResponse) => void;
  onNavigate?: (path: string) => void;
  maxItems?: number;
  compact?: boolean;
}

function formatRelativePushTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const ms = Date.now() - Date.parse(iso);
  if (!Number.isFinite(ms) || ms < 0) return "";
  const minutes = Math.floor(ms / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days}d ago`;
  const months = Math.floor(days / 30);
  return `${months}mo ago`;
}

function normalizeGitUrl(url: string | null | undefined): string {
  return (url || "")
    .trim()
    .toLowerCase()
    .replace(/\.git$/, "")
    .replace(/\/+$/, "");
}

export default function GitHubRepoImportPanel({
  enabled,
  existingProjects = [],
  initialRepos,
  initialInstallUrl,
  onProjectOpened,
  onNavigate,
  maxItems = 10,
  compact = false,
}: GitHubRepoImportPanelProps) {
  const router = useRouter();
  const navigate = useCallback(
    (path: string) => {
      if (onNavigate) {
        onNavigate(path);
        return;
      }
      router.push(path);
    },
    [onNavigate, router]
  );

  const [repos, setRepos] = useState<GitHubRepoItem[]>(initialRepos ?? []);
  const [owners, setOwners] = useState<string[]>(() => {
    if (!initialRepos) return [];
    return Array.from(new Set(initialRepos.map((r) => r.owner)));
  });
  const [installUrl, setInstallUrl] = useState(
    initialInstallUrl || "https://github.com/settings/installations"
  );
  const [selectedOwner, setSelectedOwner] = useState<string>("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [isLoading, setIsLoading] = useState(enabled && !initialRepos);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [busyRepoFullName, setBusyRepoFullName] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadRepos = useCallback(
    async (refresh = false) => {
      if (!enabled) return;
      if (refresh) setIsRefreshing(true);
      else setIsLoading(true);
      try {
        const res = await listGitHubRepos({ refresh });
        setRepos(Array.isArray(res.items) ? res.items : []);
        setOwners(
          Array.isArray(res.owners) && res.owners.length > 0
            ? res.owners
            : Array.from(new Set((res.items || []).map((r) => r.owner)))
        );
        if (res.install_url) setInstallUrl(res.install_url);
        setError(null);
      } catch (err) {
        setError(
          err instanceof Error
            ? err.message
            : "Could not load your GitHub repositories."
        );
      } finally {
        setIsLoading(false);
        setIsRefreshing(false);
      }
    },
    [enabled]
  );

  useEffect(() => {
    if (!enabled || initialRepos) return;
    let active = true;
    void listGitHubRepos()
      .then((res) => {
        if (!active) return;
        setRepos(Array.isArray(res.items) ? res.items : []);
        setOwners(
          Array.isArray(res.owners) && res.owners.length > 0
            ? res.owners
            : Array.from(new Set((res.items || []).map((r) => r.owner)))
        );
        if (res.install_url) setInstallUrl(res.install_url);
        setError(null);
      })
      .catch((err) => {
        if (!active) return;
        setError(
          err instanceof Error
            ? err.message
            : "Could not load your GitHub repositories."
        );
      })
      .finally(() => {
        if (active) setIsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [enabled, initialRepos]);

  const existingByRepoUrl = useMemo(() => {
    const map = new Map<string, ProjectResponse>();
    for (const proj of existingProjects) {
      const norm = normalizeGitUrl(proj.repo_url);
      if (norm) map.set(norm, proj);
    }
    return map;
  }, [existingProjects]);

  const filteredRepos = useMemo(() => {
    const ownerFilter = selectedOwner.toLowerCase();
    const q = searchQuery.trim().toLowerCase();
    return repos.filter((repo) => {
      if (ownerFilter !== "all" && repo.owner.toLowerCase() !== ownerFilter) {
        return false;
      }
      if (!q) return true;
      return (
        repo.full_name.toLowerCase().includes(q) ||
        (repo.description && repo.description.toLowerCase().includes(q)) ||
        (repo.language && repo.language.toLowerCase().includes(q))
      );
    });
  }, [repos, selectedOwner, searchQuery]);

  const [visibleCount, setVisibleCount] = useState(maxItems);
  const visibleRepos = useMemo(
    () => filteredRepos.slice(0, compact ? maxItems : visibleCount),
    [filteredRepos, maxItems, compact, visibleCount]
  );

  async function handleOpenIde(repo: GitHubRepoItem) {
    setBusyRepoFullName(repo.full_name);
    setError(null);
    try {
      const existing = existingByRepoUrl.get(normalizeGitUrl(repo.html_url));
      let project: ProjectResponse;
      if (existing) {
        project = existing.active_session_id
          ? existing
          : await wakeProject(existing.id);
      } else {
        project = await createGitProject({
          repoUrl: repo.html_url,
          name: repo.name,
          branch: repo.default_branch,
          autoStart: true,
        });
      }
      onProjectOpened?.(project);
      if (project.active_session_id) {
        navigate(
          `/session/${project.active_session_id}?project=${encodeURIComponent(project.id)}`
        );
      }
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : `Failed to open IDE for '${repo.full_name}'.`
      );
    } finally {
      setBusyRepoFullName(null);
    }
  }

  if (!enabled) return null;

  return (
    <section
      aria-label="Import Git Repository"
      className={compact ? "rounded-lg border border-[#E5E7EB] bg-[#F8FAFC] p-4" : ""}
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2
            className={
              compact
                ? "text-xs font-semibold text-[#111827]"
                : "text-sm font-semibold text-[#111827]"
            }
          >
            Import Git Repository
          </h2>
          <p className="mt-0.5 text-[11px] text-[#64748B]">
            One-click production deploys to{" "}
            <code className="font-mono text-[#111827]">*.branchbox.tech</code> or open
            in persistent Web IDE.
          </p>
        </div>

        <a
          href={installUrl}
          target="_blank"
          rel="noreferrer"
          className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-[11px] font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] transition-colors"
        >
          <Plus className="h-3 w-3" />
          <span>Manage GitHub Repo Access</span>
          <ExternalLink className="h-2.5 w-2.5 text-[#64748B]" />
        </a>
      </div>

      {/* Controls Row: Owner Filter + Search + Refresh */}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <select
          aria-label="Filter repositories by owner"
          value={selectedOwner}
          onChange={(e) => setSelectedOwner(e.target.value)}
          className="h-8 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#111827] focus:border-[#0891B2] focus:outline-none"
        >
          <option value="all">All accounts ({repos.length})</option>
          {owners.map((owner) => (
            <option key={owner} value={owner}>
              @{owner}
            </option>
          ))}
        </select>

        <div className="relative flex-1 min-w-[200px]">
          <Search
            className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#64748B]"
            aria-hidden="true"
          />
          <input
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search repositories..."
            aria-label="Search GitHub repositories"
            className="h-8 w-full rounded-md border border-[#E5E7EB] bg-white pl-8 pr-3 text-xs text-[#111827] placeholder:text-[#94A3B8] focus:border-[#0891B2] focus:outline-none"
          />
        </div>

        <button
          type="button"
          aria-label="Refresh GitHub repositories"
          disabled={isRefreshing || isLoading}
          onClick={() => void loadRepos(true)}
          className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-white text-[#64748B] hover:text-[#111827] disabled:opacity-50"
          title="Refresh repositories from GitHub"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`}
          />
        </button>
      </div>

      {error && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#FCA5A5] bg-[#FEF2F2] px-3 py-2 text-xs text-[#DC2626]">
          <span>{error}</span>
          {/expired|reconnect|oauth|sign in/i.test(error) && (
            <a
              href={getGitHubLoginUrl()}
              className="rounded border border-[#FCA5A5] bg-white px-2 py-0.5 text-[11px] font-medium text-[#111827] hover:bg-[#F8FAFC]"
            >
              Reconnect GitHub
            </a>
          )}
        </div>
      )}

      {isLoading ? (
        <div
          aria-label="Loading GitHub repositories"
          className="mt-3 overflow-hidden rounded-lg border border-[#E5E7EB] bg-white divide-y divide-[#E5E7EB]"
        >
          {[0, 1, 2, 3].map((idx) => (
            <div
              key={idx}
              className="flex items-center justify-between gap-3 px-4 py-3"
            >
              <div className="flex items-center gap-2.5">
                <div className="h-4 w-4 animate-pulse rounded bg-[#F1F5F9]" />
                <div className="h-3.5 w-44 animate-pulse rounded bg-[#F1F5F9]" />
                <div className="h-4 w-14 animate-pulse rounded bg-[#F1F5F9]" />
              </div>
              <div className="flex items-center gap-2">
                <div className="h-7 w-16 animate-pulse rounded-md bg-[#F1F5F9]" />
                <div className="h-7 w-16 animate-pulse rounded-md bg-[#F1F5F9]" />
              </div>
            </div>
          ))}
        </div>
      ) : visibleRepos.length === 0 ? (
        <div className="mt-3 rounded-lg border border-dashed border-[#CBD5E1] bg-[#F8FAFC] px-4 py-6 text-center">
          <p className="text-xs font-medium text-[#111827]">
            {repos.length === 0
              ? "No accessible GitHub repositories found"
              : "No repositories match your search filter"}
          </p>
          <p className="mt-1 text-[11px] text-[#64748B]">
            {repos.length === 0
              ? "Grant BranchBox access to your personal or organization repositories on GitHub."
              : "Try clearing the search query or selecting another owner account."}
          </p>
          {repos.length === 0 && (
            <a
              href={installUrl}
              target="_blank"
              rel="noreferrer"
              className="mt-3 inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-[11px] font-medium text-[#111827] hover:border-[#0891B2]"
            >
              <Plus className="h-3 w-3" />
              <span>Configure GitHub App Access</span>
            </a>
          )}
        </div>
      ) : (
        <div className="mt-3 overflow-hidden rounded-lg border border-[#E5E7EB] bg-white">
          <div className="divide-y divide-[#E5E7EB]">
            {visibleRepos.map((repo) => {
              const isBusy = busyRepoFullName === repo.full_name;
              const pushedAgo = formatRelativePushTime(repo.pushed_at);
              const importHref = `/new?repo=${encodeURIComponent(
                repo.full_name
              )}&branch=${encodeURIComponent(repo.default_branch)}`;

              return (
                <div
                  key={`${repo.id}-${repo.full_name}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 hover:bg-[#F8FAFC]/60 transition-colors"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      {repo.private ? (
                        <Lock
                          className="h-3.5 w-3.5 shrink-0 text-[#64748B]"
                          aria-label="Private repository"
                        />
                      ) : (
                        <FolderGit2
                          className="h-3.5 w-3.5 shrink-0 text-[#64748B]"
                          aria-label="Public repository"
                        />
                      )}
                      <span
                        title={repo.full_name}
                        className="truncate text-xs font-semibold text-[#111827]"
                      >
                        {repo.full_name}
                      </span>
                      <span className="inline-flex items-center rounded border border-[#E5E7EB] bg-[#F8FAFC] px-1.5 py-0.5 text-[10px] font-medium text-[#64748B]">
                        {repo.private ? "Private" : "Public"}
                      </span>
                      {repo.language && (
                        <span className="inline-flex items-center rounded border border-[#E5E7EB] bg-white px-1.5 py-0.5 text-[10px] font-medium text-[#64748B]">
                          {repo.language}
                        </span>
                      )}
                      <span className="hidden sm:inline-flex items-center gap-1 font-mono text-[10px] text-[#64748B]">
                        <GitBranch className="h-2.5 w-2.5" />
                        {repo.default_branch}
                      </span>
                      {pushedAgo && (
                        <span className="text-[11px] text-[#94A3B8]">
                          · {pushedAgo}
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-1.5">
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => void handleOpenIde(repo)}
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2.5 text-xs font-medium text-[#64748B] hover:border-[#111827] hover:text-[#111827] disabled:opacity-50"
                    >
                      <Code2 className="h-3 w-3" />
                      <span>{isBusy ? "Opening..." : "Open IDE"}</span>
                    </button>

                    <Link
                      href={importHref}
                      className="inline-flex h-7 items-center gap-1 rounded-md bg-[#111827] px-3 text-xs font-medium text-white hover:bg-[#1F2937] transition-colors"
                    >
                      <span>Import</span>
                      <ArrowRight className="h-3 w-3" />
                    </Link>
                  </div>
                </div>
              );
            })}
          </div>
          {filteredRepos.length > visibleRepos.length && (
            <div className="flex items-center justify-between border-t border-[#E5E7EB] bg-[#F8FAFC] px-4 py-2 text-[11px] text-[#64748B]">
              <span>
                Showing {visibleRepos.length} of {filteredRepos.length} matching
                repositories
              </span>
              {compact ? (
                <Link
                  href="/dashboard"
                  className="font-medium text-[#0891B2] hover:underline"
                >
                  Browse all in Dashboard →
                </Link>
              ) : (
                <button type="button" onClick={() => setVisibleCount((count) => count + maxItems)} className="font-medium text-[#0891B2]">Show more repositories</button>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
