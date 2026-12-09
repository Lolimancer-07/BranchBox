"use client";

import { useCallback, useEffect, useState } from "react";

import {
  fetchAuthConfig,
  fetchCurrentUser,
  logoutSession,
} from "../lib/auth-client";
import { getGitHubLoginUrl, isGitHubAccountUser } from "../lib/projects-client";
import type { AuthConfigResponse, AuthUserResponse } from "../components/types";

export interface UseCurrentUserResult {
  user: AuthUserResponse | null;
  authConfig: AuthConfigResponse | null;
  isLoading: boolean;
  isGitHubSignedIn: boolean;
  error: string | null;
  refreshUser: () => Promise<AuthUserResponse | null>;
  logout: () => Promise<void>;
  loginWithGitHub: (nextPath?: string) => void;
}

export function useCurrentUser(): UseCurrentUserResult {
  const [user, setUser] = useState<AuthUserResponse | null>(null);
  const [authConfig, setAuthConfig] = useState<AuthConfigResponse | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refreshUser = useCallback(async (): Promise<AuthUserResponse | null> => {
    try {
      const [cfg, current] = await Promise.all([
        fetchAuthConfig().catch(() => null),
        fetchCurrentUser().catch(() => null),
      ]);
      if (cfg) {
        setAuthConfig(cfg);
      }
      setUser(current);
      setError(null);
      return current;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load user session.");
      return null;
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const [cfg, current] = await Promise.all([
          fetchAuthConfig().catch(() => null),
          fetchCurrentUser().catch(() => null),
        ]);
        if (!active) return;
        if (cfg) setAuthConfig(cfg);
        setUser(current);
        setError(null);
      } catch (err) {
        if (!active) return;
        setError(err instanceof Error ? err.message : "Failed to load user session.");
      } finally {
        if (active) setIsLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const logout = useCallback(async () => {
    await logoutSession();
    setUser(null);
  }, []);

  const loginWithGitHub = useCallback((nextPath?: string) => {
    if (typeof window === "undefined") return;
    window.location.assign(getGitHubLoginUrl(nextPath));
  }, []);

  return {
    user,
    authConfig,
    isLoading,
    isGitHubSignedIn: isGitHubAccountUser(user),
    error,
    refreshUser,
    logout,
    loginWithGitHub,
  };
}
