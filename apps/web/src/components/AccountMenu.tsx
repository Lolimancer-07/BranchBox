"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import {
  ChevronDown,
  FolderGit2,
  Github,
  KeyRound,
  LifeBuoy,
  LogOut,
  Mail,
  ShieldCheck,
} from "lucide-react";

import type { AuthConfigResponse, AuthUserResponse } from "./types";
import { getGitHubLoginUrl, isGitHubAccountUser } from "../lib/projects-client";
import { getSupportMailtoHref, SUPPORT_EMAIL } from "../lib/support";
import McpConnectModal from "./McpConnectModal";

interface AccountMenuProps {
  user: AuthUserResponse | null;
  authConfig?: AuthConfigResponse | null;
  onLogout?: () => Promise<void> | void;
  onGitHubLogin?: () => void;
  nextPath?: string;
  compact?: boolean;
  showDashboardLink?: boolean;
}

export default function AccountMenu({
  user,
  authConfig,
  onLogout,
  onGitHubLogin,
  nextPath,
  compact = false,
  showDashboardLink = true,
}: AccountMenuProps) {
  const [open, setOpen] = useState(false);
  const [mcpModalOpen, setMcpModalOpen] = useState(false);
  const [isLoggingOut, setIsLoggingOut] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  const isGitHubUser = isGitHubAccountUser(user);
  const githubEnabled = authConfig?.github_oauth_enabled !== false;
  const loginHref = getGitHubLoginUrl(nextPath);

  useEffect(() => {
    if (!open) return;

    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setOpen(false);
      }
    }

    function handleOutsideClick(e: MouseEvent) {
      if (
        containerRef.current &&
        !containerRef.current.contains(e.target as Node)
      ) {
        setOpen(false);
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    document.addEventListener("mousedown", handleOutsideClick);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      document.removeEventListener("mousedown", handleOutsideClick);
    };
  }, [open]);

  if (!isGitHubUser) {
    const isAdminOrPasscode =
      Boolean(user?.authenticated) &&
      (user?.auth_provider === "passcode" || user?.auth_provider === "admin");

    return (
      <div className="flex items-center gap-2">
        {showDashboardLink && isAdminOrPasscode && (
          <Link
            href="/dashboard"
            className="inline-flex items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-2.5 py-1 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] transition-colors"
          >
            <FolderGit2 className="h-3.5 w-3.5 text-[#64748B]" />
            <span>My Projects</span>
          </Link>
        )}
        {githubEnabled ? (
          <a
            href={loginHref}
            onClick={(e) => {
              if (onGitHubLogin) {
                e.preventDefault();
                onGitHubLogin();
              }
            }}
            className={`inline-flex items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] hover:bg-[#ECFEFF]/50 transition-colors ${
              compact ? "h-7 px-2.5 text-xs" : "h-8 px-3 text-xs"
            }`}
          >
            <Github className="h-3.5 w-3.5 shrink-0" />
            <span>Sign in with GitHub</span>
          </a>
        ) : (
          <span
            title="Configure GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET to enable GitHub login"
            className={`inline-flex items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-[#F8FAFC] font-medium text-[#64748B] ${
              compact ? "h-7 px-2.5 text-xs" : "h-8 px-3 text-xs"
            }`}
          >
            <Github className="h-3.5 w-3.5 shrink-0" />
            <span>GitHub OAuth Off</span>
          </span>
        )}
        {isAdminOrPasscode && (
          <a
            href={getSupportMailtoHref("BranchBox Support")}
            className="hidden sm:inline-flex items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2 py-1 text-xs font-medium text-[#64748B] hover:border-[#0891B2] hover:text-[#0891B2] transition-colors"
            title={`Contact support (${SUPPORT_EMAIL})`}
          >
            <Mail className="h-3.5 w-3.5" />
            <span>Support</span>
          </a>
        )}
        {isAdminOrPasscode && onLogout && (
          <button
            type="button"
            disabled={isLoggingOut}
            onClick={async () => {
              setIsLoggingOut(true);
              try {
                await onLogout();
              } finally {
                setIsLoggingOut(false);
              }
            }}
            className="inline-flex items-center gap-1 rounded-md border border-[#E5E7EB] bg-white px-2 py-1 text-xs font-medium text-[#64748B] hover:text-[#DC2626] hover:border-[#FCA5A5] transition-colors disabled:opacity-50"
            title="Sign out"
          >
            <LogOut className="h-3.5 w-3.5" />
          </button>
        )}
      </div>
    );
  }

  const username = user?.username || user?.display_name || "github";
  const displayName = user?.display_name || username;
  const avatarUrl =
    user?.avatar_url &&
    (user.avatar_url.startsWith("https://") || user.avatar_url.startsWith("http://"))
      ? user.avatar_url
      : null;

  return (
    <div ref={containerRef} className="relative flex items-center gap-2">
      {showDashboardLink && !compact && (
        <Link
          href="/dashboard"
          className="hidden sm:inline-flex items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white px-2.5 h-8 text-xs font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] transition-colors"
        >
          <FolderGit2 className="h-3.5 w-3.5 text-[#64748B]" />
          <span>My Projects</span>
        </Link>
      )}
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`Account menu for @${username}`}
        onClick={() => setOpen((prev) => !prev)}
        className={`inline-flex items-center gap-1.5 rounded-md border border-[#E5E7EB] bg-white font-medium text-[#111827] hover:bg-[#F8FAFC] transition-colors ${
          compact ? "h-7 px-2 text-xs" : "h-8 px-2.5 text-xs"
        }`}
      >
        {avatarUrl ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={avatarUrl}
            alt={`@${username}`}
            className="h-4 w-4 rounded-full border border-[#E5E7EB] object-cover"
          />
        ) : (
          <span className="inline-flex h-4 w-4 items-center justify-center rounded-full bg-[#ECFEFF] text-[10px] font-semibold text-[#0891B2]">
            {username.slice(0, 1).toUpperCase()}
          </span>
        )}
        <span className="max-w-[110px] truncate font-mono text-[11px] text-[#111827]">
          @{username}
        </span>
        <ChevronDown className="h-3.5 w-3.5 text-[#64748B]" />
      </button>

      {open && (
        <div
          role="menu"
          className="absolute right-0 top-full z-50 mt-1.5 w-56 rounded-lg border border-[#E5E7EB] bg-white py-1 shadow-sm"
        >
          <div className="border-b border-[#E5E7EB] px-3 py-2">
            <div className="flex items-center gap-1.5">
              <span className="truncate text-xs font-semibold text-[#111827]">
                {displayName}
              </span>
              <span className="inline-flex items-center gap-0.5 rounded bg-[#ECFEFF] px-1.5 py-0.5 text-[10px] font-medium text-[#0891B2]">
                <ShieldCheck className="h-2.5 w-2.5" />
                GitHub
              </span>
            </div>
            <p className="truncate font-mono text-[11px] text-[#64748B]">
              @{username}
            </p>
            {user?.email && (
              <p className="mt-0.5 truncate text-[11px] text-[#64748B]">
                {user.email}
              </p>
            )}
          </div>

          <Link
            href="/dashboard"
            role="menuitem"
            onClick={() => setOpen(false)}
            className="flex items-center gap-2 px-3 py-2 text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
          >
            <FolderGit2 className="h-3.5 w-3.5 text-[#64748B]" />
            <span>My Projects</span>
          </Link>

          {onLogout && (
            <>
              <div className="my-1 border-t border-[#E5E7EB]" />
              <button
                type="button"
                role="menuitem"
                disabled={isLoggingOut}
                onClick={async () => {
                  setIsLoggingOut(true);
                  try {
                    await onLogout();
                    setOpen(false);
                  } finally {
                    setIsLoggingOut(false);
                  }
                }}
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-xs font-medium text-[#DC2626] hover:bg-[#FEF2F2] disabled:opacity-50"
              >
                <LogOut className="h-3.5 w-3.5" />
                <span>{isLoggingOut ? "Signing out..." : "Sign out"}</span>
              </button>
            </>
          )}
          {user?.authenticated && (
            <>
              <div className="my-1 border-t border-[#E5E7EB]" />
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setOpen(false);
                  setMcpModalOpen(true);
                }}
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-xs font-medium text-[#111827] hover:bg-[#F8FAFC] disabled:opacity-50"
              >
                <KeyRound className="h-3.5 w-3.5 text-[#0891B2]" />
                <span>Connect AI Agent (MCP)</span>
              </button>
              <a
                href={getSupportMailtoHref("BranchBox Support")}
                role="menuitem"
                onClick={() => setOpen(false)}
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-xs font-medium text-[#111827] hover:bg-[#F8FAFC]"
              >
                <LifeBuoy className="h-3.5 w-3.5 text-[#64748B]" />
                <span className="truncate">Support ({SUPPORT_EMAIL})</span>
              </a>
            </>
          )}
        </div>
      )}

      {mcpModalOpen && (
        <McpConnectModal
          open={mcpModalOpen}
          onClose={() => setMcpModalOpen(false)}
        />
      )}
    </div>
  );
}
