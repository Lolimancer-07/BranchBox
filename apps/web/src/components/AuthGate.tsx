"use client";

import { FormEvent, ReactNode, useCallback, useEffect, useState } from "react";
import { KeyRound, Lock, ShieldCheck } from "lucide-react";
import {
  fetchAuthConfig,
  fetchCurrentUser,
  loginGuest,
  loginLocalDev,
  loginWithPasscode,
  logoutSession,
} from "../lib/auth-client";
import { AuthConfigResponse, AuthUserResponse } from "./types";

interface AuthGateProps {
  children: (ctx: { user: AuthUserResponse; onLogout: () => Promise<void> }) => ReactNode;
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
      <div className="flex min-h-screen items-center justify-center bg-[#FFFFFF] text-xs text-[#52525B]">
        Verifying BranchBox session...
      </div>
    );
  }

  if (!user) {
    if (config?.public_access_enabled) {
      return (
        <div className="flex min-h-screen items-center justify-center bg-[#F4F4F5] p-6">
          <div className="w-full max-w-sm rounded-lg border border-[#E4E4E7] bg-[#FFFFFF] p-6 text-center shadow-sm">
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
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-md bg-[#0891B2]/10 text-[#0891B2]">
              <Lock className="h-4 w-4" />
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

  return <>{children({ user, onLogout: handleLogout })}</>;
}
