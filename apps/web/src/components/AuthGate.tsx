"use client";

import { FormEvent, ReactNode, useCallback, useEffect, useState } from "react";
import { KeyRound, ShieldCheck } from "lucide-react";
import { BrandMark } from "./BrandLogo";
import {
  fetchAuthConfig,
  fetchCurrentUser,
  loginGuest,
  loginLocalDev,
  loginWithPasscode,
  logoutSession,
} from "../lib/auth-client";
import { AuthConfigResponse, AuthUserResponse } from "./types";
import { getGitHubLoginUrl } from "../lib/projects-client";

interface AuthGateProps {
  children: (ctx: {
    user: AuthUserResponse;
    onLogout: () => Promise<void>;
    authConfig: AuthConfigResponse | null;
  }) => ReactNode;
}

export function AuthGate({ children }: AuthGateProps) {
  const [user, setUser] = useState<AuthUserResponse | null>(null);
  const [config, setConfig] = useState<AuthConfigResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [accessKey, setAccessKey] = useState("");
  const [username, setUsername] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const initializeAuth = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [me, cfg] = await Promise.all([
        fetchCurrentUser(),
        fetchAuthConfig().catch(() => null),
      ]);
      setConfig(cfg);
      if (me) {
        setUser(me);
        return;
      }
      if (cfg?.public_access_enabled) {
        const guest = await loginGuest();
        setUser(guest);
        return;
      }
      setUser(null);
    } catch (err) {
      setUser(null);
      setError(err instanceof Error ? err.message : "Could not initialize session.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    void (async () => {
      if (active) {
        await initializeAuth();
      }
    })();
    return () => {
      active = false;
    };
  }, [initializeAuth]);

  const handlePasscodeSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!accessKey.trim()) {
      setError("Enter your access key to continue.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const signedIn = await loginWithPasscode(accessKey.trim(), username.trim());
      setUser(signedIn);
      setAccessKey("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleLocalDevSignIn = async () => {
    setSubmitting(true);
    setError(null);
    try {
      const signedIn = await loginLocalDev(username.trim() || "local-dev");
      setUser(signedIn);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Local dev login failed.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleLogout = useCallback(async () => {
    await logoutSession();
    setUser(null);
  }, []);

  if (loading) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center gap-3 bg-[#FFFFFF] text-xs text-[#64748B]">
        <BrandMark size={24} />
        <span>Verifying BranchBox session...</span>
      </div>
    );
  }

  if (!user) {
    if (config?.public_access_enabled) {
      return (
        <div className="flex min-h-screen items-center justify-center bg-[#F4F4F5] p-6">
          <div className="w-full max-w-sm rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6 text-center shadow-sm">
            <div className="mb-3 flex justify-center">
              <BrandMark size={24} />
            </div>
            <h1 className="text-sm font-semibold text-[#18181B]">Starting BranchBox Workspace</h1>
            <p className="mt-1.5 text-xs text-[#52525B]">
              {error ?? "Control plane is warming up. Please retry in a moment."}
            </p>
            <button
              type="button"
              onClick={() => void initializeAuth()}
              className="mt-4 inline-flex items-center justify-center rounded bg-[#0891B2] px-4 py-2 text-xs font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490]"
            >
              Retry Connection
            </button>
          </div>
        </div>
      );
    }

    return (
      <div className="flex min-h-screen items-center justify-center bg-[#F4F4F5] p-6">
        <div className="w-full max-w-md rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6 shadow-sm">
          <div className="mb-4 flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[#E5E7EB] bg-[#FFFFFF]">
              <BrandMark size={20} />
            </span>
            <div>
              <h1 className="text-sm font-semibold text-[#18181B]">Sign in to BranchBox</h1>
              <p className="text-[11px] text-[#52525B]">
                Protected control plane · HttpOnly session + CSRF isolation
              </p>
            </div>
          </div>

          <form onSubmit={(e) => void handlePasscodeSubmit(e)} className="space-y-3">
            <div>
              <label className="mb-1 block text-[11px] font-medium text-[#18181B]">
                Operator Handle (optional)
              </label>
              <input
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="e.g. rishi"
                className="w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 py-2 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none"
              />
            </div>

            <div>
              <label className="mb-1 block text-[11px] font-medium text-[#18181B]">
                Access Key
              </label>
              <div className="relative">
                <input
                  type="password"
                  value={accessKey}
                  onChange={(e) => setAccessKey(e.target.value)}
                  placeholder="Enter access key"
                  className="w-full rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 py-2 pr-9 font-mono text-xs text-[#18181B] focus:border-[#0891B2] focus:outline-none"
                />
                <KeyRound className="pointer-events-none absolute right-2.5 top-2.5 h-4 w-4 text-[#71717A]" />
              </div>
            </div>

            {error && (
              <div className="rounded border border-[#DC2626]/30 bg-[#FEF2F2] px-3 py-2 text-[11px] text-[#B91C1C]">
                {error}
              </div>
            )}

            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded bg-[#0891B2] px-4 py-2 text-xs font-medium text-[#FFFFFF] transition-colors hover:bg-[#0E7490] disabled:opacity-50"
            >
              {submitting ? "Signing in..." : "Sign in with Access Key"}
            </button>
          </form>

          {config?.github_oauth_enabled && (
            <div className="mt-4 border-t border-[#E4E4E7] pt-4">
              <a
                href={getGitHubLoginUrl("/dashboard")}
                className="flex w-full items-center justify-center gap-2 rounded-md border border-[#E5E7EB] bg-white px-4 py-2 text-xs font-medium text-[#111827] hover:border-[#0891B2] hover:text-[#0891B2] transition-colors"
              >
                <svg
                  className="h-4 w-4"
                  viewBox="0 0 24 24"
                  fill="currentColor"
                  aria-hidden="true"
                >
                  <path
                    fillRule="evenodd"
                    clipRule="evenodd"
                    d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.53 1.032 1.53 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"
                  />
                </svg>
                <span>Sign in with GitHub</span>
              </a>
            </div>
          )}

          {config?.allow_insecure_local && (
            <div className="mt-4 border-t border-[#E4E4E7] pt-4">
              <button
                type="button"
                disabled={submitting}
                onClick={() => void handleLocalDevSignIn()}
                className="inline-flex w-full items-center justify-center gap-1.5 rounded border border-[#E4E4E7] bg-[#F4F4F5] px-4 py-2 text-xs font-medium text-[#18181B] transition-colors hover:border-[#0891B2] hover:text-[#0891B2] disabled:opacity-50"
              >
                <ShieldCheck className="h-3.5 w-3.5 text-[#0891B2]" />
                <span>Continue in Local Dev Mode (loopback HTTP)</span>
              </button>
            </div>
          )}
        </div>
      </div>
    );
  }

  return <>{children({ user, onLogout: handleLogout, authConfig: config })}</>;
}
