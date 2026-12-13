import { apiFetch } from "./auth-client";
import {
  getApiHttpBase,
  readApiJson,
  type ApiTokenCreateResponse,
  type ApiTokenListResponse,
  type AuthUserResponse,
  type CustomDomainListResponse,
  type CustomDomainResponse,
  type CustomDomainVerifyResponse,
  type DeleteCustomDomainResponse,
  type DeleteDeploymentResponse,
  type DeleteProjectResponse,
  type DeploymentDetailResponse,
  type DeploymentLogsResponse,
  type DeploymentMetricsResponse,
  type DeploymentResponse,
  type DeploymentStreamEvent,
  type GitHubInspectResponse,
  type GitHubInstallUrlResponse,
  type GitHubRepoListResponse,
  type GitStatusResponse,
  type ProjectDeploymentsResponse,
  type ProjectResponse,
  type ProjectSecretsResponse,
  type ProjectServiceInput,
  type ServiceType,
  type SessionOverrides,
  type SubdomainCheckResponse,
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
  attachManagedPg?: boolean;
  attachManagedRedis?: boolean;
  services?: ProjectServiceInput[];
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
      attach_managed_pg: params.attachManagedPg ?? false,
      attach_managed_redis: params.attachManagedRedis ?? false,
      services: params.services && params.services.length > 0 ? params.services : undefined,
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

export async function listApiTokens(): Promise<ApiTokenListResponse> {
  const res = await apiFetch("/api/tokens");
  return readApiJson<ApiTokenListResponse>(res, "Failed to load API tokens.");
}

export async function createApiToken(
  name: string
): Promise<ApiTokenCreateResponse> {
  const res = await apiFetch("/api/tokens", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  return readApiJson<ApiTokenCreateResponse>(res, "Failed to create API token.");
}

export async function revokeApiToken(
  tokenId: string
): Promise<ApiTokenListResponse> {
  const res = await apiFetch(`/api/tokens/${encodeURIComponent(tokenId)}`, {
    method: "DELETE",
  });
  return readApiJson<ApiTokenListResponse>(res, "Failed to revoke API token.");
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
    service_type?: ServiceType;
    scale_to_zero?: boolean;
    idle_timeout_seconds?: number;
    enable_data_volume?: boolean;
    async_mode?: boolean;
    root_dir?: string;
    framework_preset?: string;
    install_cmd?: string;
    build_cmd?: string;
    start_cmd?: string;
    output_dir?: string;
    release_command?: string;
    strip_amd64_platform?: boolean;
    auto_deploy?: boolean;
    attach_managed_pg?: boolean;
    attach_managed_redis?: boolean;
    services?: ProjectServiceInput[];
  }
): Promise<DeploymentResponse> {
  const qs = params?.async_mode ? "?async=1" : "";
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/deploy${qs}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      subdomain: params?.subdomain?.trim() || undefined,
      branch: params?.branch?.trim() || undefined,
      service_type: params?.service_type,
      scale_to_zero: params?.scale_to_zero,
      idle_timeout_seconds: params?.idle_timeout_seconds,
      enable_data_volume: params?.enable_data_volume,
      async_mode: params?.async_mode ?? false,
      root_dir: params?.root_dir?.trim() || undefined,
      framework_preset: params?.framework_preset?.trim() || undefined,
      install_cmd: params?.install_cmd !== undefined ? params.install_cmd : undefined,
      build_cmd: params?.build_cmd !== undefined ? params.build_cmd : undefined,
      start_cmd: params?.start_cmd !== undefined ? params.start_cmd : undefined,
      output_dir: params?.output_dir !== undefined ? params.output_dir : undefined,
      release_command: params?.release_command !== undefined ? params.release_command : undefined,
      strip_amd64_platform: params?.strip_amd64_platform,
      auto_deploy: params?.auto_deploy,
      attach_managed_pg: params?.attach_managed_pg,
      attach_managed_redis: params?.attach_managed_redis,
      services: params?.services && params.services.length > 0 ? params.services : undefined,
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
  params: {
    service_type?: ServiceType;
    scale_to_zero?: boolean;
    idle_timeout_seconds?: number;
    auto_deploy?: boolean;
    branch?: string;
    root_dir?: string;
    framework_preset?: string;
    install_cmd?: string;
    build_cmd?: string;
    start_cmd?: string;
    output_dir?: string;
    release_command?: string;
  }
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

export async function listGitHubRepos(params?: {
  q?: string;
  owner?: string;
  refresh?: boolean;
}): Promise<GitHubRepoListResponse> {
  const qs = new URLSearchParams();
  if (params?.q?.trim()) qs.set("q", params.q.trim());
  if (params?.owner?.trim()) qs.set("owner", params.owner.trim());
  if (params?.refresh) qs.set("refresh", "1");
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await apiFetch(`/api/github/repos${suffix}`);
  return readApiJson<GitHubRepoListResponse>(res, "Failed to load GitHub repositories.");
}

export async function getGitHubInstallUrl(): Promise<GitHubInstallUrlResponse> {
  const res = await apiFetch("/api/github/install-url");
  return readApiJson<GitHubInstallUrlResponse>(
    res,
    "Failed to resolve GitHub App installation URL."
  );
}

export async function inspectGitHubRepo(params: {
  full_name: string;
  branch?: string;
  root_dir?: string;
}): Promise<GitHubInspectResponse> {
  const res = await apiFetch("/api/github/inspect", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      full_name: params.full_name.trim(),
      branch: params.branch?.trim() || undefined,
      root_dir: params.root_dir?.trim() || undefined,
    }),
  });
  return readApiJson<GitHubInspectResponse>(
    res,
    "Failed to inspect GitHub repository."
  );
}

export async function checkSubdomainAvailability(
  subdomain: string,
  projectId?: string
): Promise<SubdomainCheckResponse> {
  const qs = new URLSearchParams({ subdomain: subdomain.trim() });
  if (projectId?.trim()) qs.set("project_id", projectId.trim());
  const res = await apiFetch(`/api/deployments/check-subdomain?${qs.toString()}`);
  return readApiJson<SubdomainCheckResponse>(
    res,
    "Failed to validate deployment subdomain."
  );
}

export async function getDeploymentDetail(
  projectId: string,
  deployId: string
): Promise<DeploymentDetailResponse> {
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/deployments/${encodeURIComponent(deployId)}`
  );
  return readApiJson<DeploymentDetailResponse>(
    res,
    "Failed to load deployment details."
  );
}

export async function promoteDeployment(
  deployId: string
): Promise<DeploymentResponse> {
  const res = await apiFetch(
    `/api/deployments/${encodeURIComponent(deployId)}/promote`,
    { method: "POST" }
  );
  return readApiJson<DeploymentResponse>(res, "Failed to promote deployment.");
}

export function subscribeDeploymentStream(
  projectId: string,
  deployId: string,
  handlers: {
    onEvent: (event: DeploymentStreamEvent) => void;
    onError?: (err: Error) => void;
  }
): () => void {
  const controller = new AbortController();
  const path = `/api/projects/${encodeURIComponent(projectId)}/deployments/${encodeURIComponent(
    deployId
  )}/stream`;

  void (async () => {
    try {
      const res = await apiFetch(path, {
        headers: { Accept: "text/event-stream" },
        signal: controller.signal,
      });
      if (!res.ok) {
        throw new Error(`Deployment stream failed (HTTP ${res.status}).`);
      }
      if (!res.body) return;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const chunks = buffer.split("\n\n");
        buffer = chunks.pop() ?? "";
        for (const chunk of chunks) {
          for (const rawLine of chunk.split("\n")) {
            const trimmed = rawLine.trim();
            if (!trimmed.startsWith("data:")) continue;
            const jsonText = trimmed.slice(5).trim();
            if (!jsonText) continue;
            try {
              const parsed = JSON.parse(jsonText) as DeploymentStreamEvent;
              handlers.onEvent(parsed);
            } catch {
              // Skip malformed chunk cleanly
            }
          }
        }
      }
    } catch (err) {
      if (controller.signal.aborted) return;
      handlers.onError?.(
        err instanceof Error ? err : new Error("Deployment stream connection error.")
      );
    }
  })();

  return () => {
    controller.abort();
  };
}
