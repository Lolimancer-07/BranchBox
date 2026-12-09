import { apiFetch } from "./auth-client";
import {
  getApiHttpBase,
  readApiJson,
  type AuthUserResponse,
  type DeleteProjectResponse,
  type GitStatusResponse,
  type ProjectResponse,
  type ProjectSecretsResponse,
  type SessionOverrides,
} from "../components/types";

export function isGitHubAccountUser(
  user: AuthUserResponse | null | undefined
): boolean {
  if (!user || !user.authenticated) {
    return false;
  }
  if (user.auth_provider === "github") {
    return true;
  }
  if (
    typeof user.user_id === "string" &&
    (user.user_id.startsWith("guest:") || user.user_id.startsWith("local:"))
  ) {
    return false;
  }
  return Boolean(user.username && user.auth_provider !== "passcode" && user.auth_provider !== "admin");
}

export function sanitizeNextPath(nextPath?: string): string {
  if (!nextPath || !nextPath.startsWith("/") || nextPath.startsWith("//")) {
    return "/dashboard";
  }
  return nextPath;
}

export function getGitHubLoginUrl(nextPath?: string): string {
  const safeNext = sanitizeNextPath(
    nextPath ??
      (typeof window !== "undefined"
        ? `${window.location.pathname}${window.location.search}`
        : "/dashboard")
  );
  return `${getApiHttpBase()}/api/auth/github/login?next=${encodeURIComponent(safeNext)}`;
}

export async function listProjects(): Promise<ProjectResponse[]> {
  const res = await apiFetch("/api/projects");
  const data = await readApiJson<ProjectResponse[] | { items?: ProjectResponse[] }>(
    res,
    "Failed to load projects."
  );
  if (Array.isArray(data)) {
    return data;
  }
  return Array.isArray(data?.items) ? data.items : [];
}

export async function getProject(
  projectId: string,
  options?: { autoWake?: boolean }
): Promise<ProjectResponse> {
  const qs = options?.autoWake ? "?auto_wake=true" : "";
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}${qs}`);
  return readApiJson<ProjectResponse>(res, "Failed to load project.");
}

export async function createGitProject(params: {
  repoUrl: string;
  name?: string;
  branch?: string;
  overrides?: SessionOverrides | null;
  secrets?: Record<string, string>;
  autoStart?: boolean;
}): Promise<ProjectResponse> {
  const res = await apiFetch("/api/projects", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      repo_url: params.repoUrl.trim(),
      name: params.name?.trim() || undefined,
      branch: params.branch?.trim() || undefined,
      overrides: params.overrides ?? undefined,
      secrets: params.secrets && Object.keys(params.secrets).length > 0 ? params.secrets : undefined,
      auto_start: params.autoStart ?? true,
    }),
  });
  return readApiJson<ProjectResponse>(res, "Failed to create persistent project.");
}

export async function wakeProject(projectId: string): Promise<ProjectResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/wake`, {
    method: "POST",
  });
  return readApiJson<ProjectResponse>(res, "Failed to wake workspace.");
}

export async function sleepProject(projectId: string): Promise<ProjectResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/sleep`, {
    method: "POST",
  });
  return readApiJson<ProjectResponse>(res, "Failed to put workspace to sleep.");
}

export async function deleteProject(projectId: string): Promise<DeleteProjectResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}`, {
    method: "DELETE",
  });
  return readApiJson<DeleteProjectResponse>(res, "Failed to delete project.");
}

export async function listProjectSecrets(
  projectId: string
): Promise<ProjectSecretsResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/secrets`);
  return readApiJson<ProjectSecretsResponse>(res, "Failed to load project secrets.");
}

export async function upsertProjectSecrets(
  projectId: string,
  secrets: Record<string, string>
): Promise<ProjectSecretsResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/secrets`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ secrets }),
  });
  return readApiJson<ProjectSecretsResponse>(res, "Failed to save project secrets.");
}

export async function deleteProjectSecret(
  projectId: string,
  key: string
): Promise<ProjectSecretsResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/secrets/${encodeURIComponent(key)}`,
    { method: "DELETE" }
  );
  return readApiJson<ProjectSecretsResponse>(res, `Failed to delete secret '${key}'.`);
}

export async function getProjectGitStatus(
  projectId: string
): Promise<GitStatusResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/git-status`);
  return readApiJson<GitStatusResponse>(res, "Failed to read Git status.");
}
