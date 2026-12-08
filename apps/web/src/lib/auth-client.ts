"use client";

import {
  AuthConfigResponse,
  AuthUserResponse,
  WsTokenResponse,
  getApiHttpBase,
  readApiJson,
} from "../components/types";

let inMemoryCsrfToken = "";

export function getCsrfToken(): string {
  return inMemoryCsrfToken;
}

export function setCsrfToken(token: string): void {
  inMemoryCsrfToken = token || "";
}

export async function ensureCsrfToken(): Promise<string> {
  if (inMemoryCsrfToken) {
    return inMemoryCsrfToken;
  }
  try {
    const me = await fetchCurrentUser();
    if (me?.csrf_token) {
      inMemoryCsrfToken = me.csrf_token;
    }
  } catch {
    // Ignore when unauthenticated; caller will receive HTTP 401
  }
  return inMemoryCsrfToken;
}

export async function apiFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const method = (init.method || "GET").toUpperCase();
  const headers = new Headers(init.headers);
  const url = input.startsWith("http://") || input.startsWith("https://") ? input : `${getApiHttpBase()}${input}`;

  if (["POST", "PUT", "DELETE", "PATCH"].includes(method) && !input.startsWith("/api/auth/login")) {
    const csrf = headers.get("x-csrf-token") || (await ensureCsrfToken());
    if (csrf) {
      headers.set("X-CSRF-Token", csrf);
    }
  }

  return fetch(url, {
    ...init,
    headers,
    credentials: "include",
    cache: init.cache ?? "no-store",
  });
}

export async function fetchAuthConfig(): Promise<AuthConfigResponse> {
  const res = await fetch(`${getApiHttpBase()}/api/auth/config`, {
    credentials: "include",
    cache: "no-store",
  });
  return readApiJson<AuthConfigResponse>(res, "Failed to load auth configuration.");
}

export async function fetchCurrentUser(): Promise<AuthUserResponse | null> {
  const res = await fetch(`${getApiHttpBase()}/api/auth/me`, {
    credentials: "include",
    cache: "no-store",
  });
  if (res.status === 401 || res.status === 403) {
    setCsrfToken("");
    return null;
  }
  const user = await readApiJson<AuthUserResponse>(res, "Failed to verify session.");
  if (user.csrf_token) {
    setCsrfToken(user.csrf_token);
  }
  return user;
}

export async function loginWithPasscode(accessKey: string, username = ""): Promise<AuthUserResponse> {
  const res = await fetch(`${getApiHttpBase()}/api/auth/login`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      access_key: accessKey,
      username,
      mode: "passcode",
    }),
  });
  const user = await readApiJson<AuthUserResponse>(res, "Invalid access key.");
  if (user.csrf_token) {
    setCsrfToken(user.csrf_token);
  }
  return user;
}

export async function loginGuest(): Promise<AuthUserResponse> {
  const res = await fetch(`${getApiHttpBase()}/api/auth/login`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      access_key: "",
      username: "",
      mode: "guest",
    }),
  });
  const user = await readApiJson<AuthUserResponse>(res, "Could not initialize workspace session.");
  if (user.csrf_token) {
    setCsrfToken(user.csrf_token);
  }
  return user;
}

export async function loginLocalDev(username = "local-dev"): Promise<AuthUserResponse> {
  const res = await fetch(`${getApiHttpBase()}/api/auth/login`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      access_key: "",
      username,
      mode: "local_dev",
    }),
  });
  const user = await readApiJson<AuthUserResponse>(res, "Local dev login unavailable.");
  if (user.csrf_token) {
    setCsrfToken(user.csrf_token);
  }
  return user;
}

export async function logoutSession(): Promise<void> {
  try {
    await apiFetch("/api/auth/logout", { method: "POST" });
  } finally {
    setCsrfToken("");
  }
}

export async function requestWsToken(
  sessionId: string,
  scopes: Array<"stream" | "terminal">
): Promise<string | null> {
  try {
    const res = await apiFetch(`/api/sessions/${sessionId}/ws-token`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scopes }),
    });
    if (!res.ok) {
      return null;
    }
    const data = (await res.json()) as WsTokenResponse;
    return data.token || null;
  } catch {
    return null;
  }
}
