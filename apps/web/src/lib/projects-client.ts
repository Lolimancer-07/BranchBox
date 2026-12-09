import { apiFetch } from "./auth-client";
import {
  getApiHttpBase,
  readApiJson,
  type AuthUserResponse,
  type CustomDomainListResponse,
  type CustomDomainResponse,
  type CustomDomainVerifyResponse,
  type DeleteCustomDomainResponse,
  type DeleteDeploymentResponse,
  type DeleteProjectResponse,
  type DeploymentLogsResponse,
  type DeploymentMetricsResponse,
  type DeploymentResponse,
  type GitStatusResponse,
  type ProjectDeploymentsResponse,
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

export async function getProjectDeployment(
  projectId: string
): Promise<ProjectDeploymentsResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/deployments`);
  return readApiJson<ProjectDeploymentsResponse>(res, "Failed to load deployments.");
}

export async function triggerProjectDeploy(
  projectId: string,
  params?: {
    subdomain?: string;
    branch?: string;
    scale_to_zero?: boolean;
    idle_timeout_seconds?: number;
  }
): Promise<DeploymentResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/deploy`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      subdomain: params?.subdomain?.trim() || undefined,
      branch: params?.branch?.trim() || undefined,
      scale_to_zero: params?.scale_to_zero,
      idle_timeout_seconds: params?.idle_timeout_seconds,
    }),
  });
  return readApiJson<DeploymentResponse>(res, "Production deployment failed.");
}

export async function rollbackProjectDeployment(
  projectId: string,
  releaseId: string
): Promise<DeploymentResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments/rollback`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ release_id: releaseId }),
    }
  );
  return readApiJson<DeploymentResponse>(res, "Failed to rollback deployment.");
}

export async function stopProjectDeployment(
  projectId: string
): Promise<DeploymentResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments/stop`,
    { method: "POST" }
  );
  return readApiJson<DeploymentResponse>(res, "Failed to stop deployment.");
}

export async function restartProjectDeployment(
  projectId: string
): Promise<DeploymentResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments/restart`,
    { method: "POST" }
  );
  return readApiJson<DeploymentResponse>(res, "Failed to restart deployment.");
}

export async function deleteProjectDeployment(
  projectId: string,
  deleteData = true
): Promise<DeleteDeploymentResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments?delete_data=${deleteData ? "true" : "false"}`,
    { method: "DELETE" }
  );
  return readApiJson<DeleteDeploymentResponse>(res, "Failed to delete deployment.");
}

export async function updateProjectDeploymentSettings(
  projectId: string,
  params: { scale_to_zero?: boolean; idle_timeout_seconds?: number }
): Promise<DeploymentResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(params),
    }
  );
  return readApiJson<DeploymentResponse>(res, "Failed to update deployment settings.");
}

export async function listCustomDomains(
  projectId: string
): Promise<CustomDomainListResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/domains`);
  return readApiJson<CustomDomainListResponse>(res, "Failed to load custom domains.");
}

export async function addCustomDomain(
  projectId: string,
  domain: string
): Promise<CustomDomainResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/domains`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ domain: domain.trim() }),
  });
  return readApiJson<CustomDomainResponse>(res, "Failed to add custom domain.");
}

export async function verifyCustomDomain(
  projectId: string,
  domainId: string
): Promise<CustomDomainVerifyResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/domains/${encodeURIComponent(domainId)}/verify`,
    { method: "POST" }
  );
  return readApiJson<CustomDomainVerifyResponse>(res, "Failed to verify custom domain.");
}

export async function deleteCustomDomain(
  projectId: string,
  domainId: string
): Promise<DeleteCustomDomainResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/domains/${encodeURIComponent(domainId)}`,
    { method: "DELETE" }
  );
  return readApiJson<DeleteCustomDomainResponse>(res, "Failed to delete custom domain.");
}

export async function getDeploymentMetrics(
  projectId: string
): Promise<DeploymentMetricsResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments/metrics`
  );
  return readApiJson<DeploymentMetricsResponse>(res, "Failed to load deployment metrics.");
}

export async function getDeploymentLogs(
  projectId: string,
  tail = 200
): Promise<DeploymentLogsResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments/logs?tail=${tail}`
  );
  return readApiJson<DeploymentLogsResponse>(res, "Failed to load deployment logs.");
}
