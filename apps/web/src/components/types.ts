export type SessionStatus =
  | "queued"
  | "cloning"
  | "building"
  | "starting"
  | "running"
  | "failed"
  | "stopped";

export type BranchStatus = SessionStatus;

export type SessionAggregateStatus =
  | "initializing"
  | "running"
  | "partial"
  | "failed"
  | "stopped";

export type ResourceProfile = "small" | "standard" | "large" | "ml" | "polyglot_ml";
export type PreviewMode = "fast" | "production";
export type BuildMode =
  | "standard"
  | "nixpacks"
  | "polyglot_supervisor"
  | "native_dockerfile"
  | "static_html"
  | "recipe";
export type BackingServiceKind = "postgres" | "mysql" | "redis" | "mongo";
export type CompatTier = "A" | "B" | "C";
export type SupervisorState =
  | "STARTING"
  | "RUNNING"
  | "BACKOFF"
  | "STOPPING"
  | "EXITED"
  | "FATAL"
  | "STOPPED"
  | "UNKNOWN";

export type DiffStatus = "added" | "modified" | "removed" | "renamed";
export type TapChannel = "http" | "ws_frame";
export type FieldDiffKind = "added" | "removed" | "changed" | "type_changed";

export interface ServiceSpec {
  name: string;
  cmd: string;
  cwd: string;
  build_cmd?: string | null;
  port?: number | null;
  secondary_ports?: number[];
  priority: number;
  is_primary_web: boolean;
  requires_broker: boolean;
  kind: string;
}

export interface BackingServiceConfig {
  kind: BackingServiceKind;
  version?: string | null;
  database?: string | null;
  env_var?: string | null;
}

export interface BackingServiceHealth {
  kind: BackingServiceKind;
  container_id?: string | null;
  running: boolean;
  ready: boolean;
  detail: string;
}

export interface HealthcheckConfig {
  path: string;
  port?: number | null;
  expected_status: number[];
  timeout_seconds: number;
  tcp_only: boolean;
}

export interface StageTimings {
  started_at?: string | null;
  completed_at?: string | null;
  preflight_ms?: number | null;
  clone_ms?: number | null;
  detect_ms?: number | null;
  backing_ms?: number | null;
  build_queue_ms?: number | null;
  build_ms?: number | null;
  image_load_ms?: number | null;
  migrate_ms?: number | null;
  container_start_ms?: number | null;
  health_probe_ms?: number | null;
  time_to_first_log_ms?: number | null;
  time_to_running_ms?: number | null;
  total_ms?: number | null;
  build_cache_hit?: boolean;
  build_deduped?: boolean;
  clone_cache_hit?: boolean;
  registry_cache_hit?: boolean;
  build_key?: string | null;
  stages_ms?: Record<string, number>;
}

export interface DiagnosticDetail {
  code?: string;
  title?: string;
  cause?: string;
  file?: string | null;
  line?: number | null;
  fix?: string;
  error_code: string;
  failing_stage: string;
  category: "user_actionable" | "repo_config" | "platform" | "capacity" | "cancelled";
  summary: string;
  suggested_action: string;
  retryable_with_overrides: boolean;
  log_tail: string[];
}

export interface ServiceOverride {
  name: string;
  cmd: string;
  cwd?: string;
  build_cmd?: string | null;
  port?: number | null;
  is_primary_web?: boolean;
}

export type DeployMode = "manual" | "auto";
export type ManualRuntime = "node20" | "python312" | "polyglot" | "static" | "dockerfile";
export type SourceMode = "git" | "workspace";
export type HostingMode = "scale_to_zero" | "always_on";

export interface ManualDeployConfig {
  deploy_mode: "manual";
  runtime: ManualRuntime;
  root_directory: string;
  install_command?: string | null;
  build_command?: string | null;
  start_command?: string | null;
  output_directory?: string | null;
  dockerfile_path?: string | null;
  app_port: number;
  healthcheck_path: string;
  env_vars: Record<string, string>;
  branch: string;
  source_mode: SourceMode;
  hosting_mode: HostingMode;
  idle_sleep_minutes: number;
  auto_deploy_on_push: boolean;
}

export interface SessionOverrides {
  root_subdir?: string | null;
  selected_apps?: string[];
  dockerfile_path?: string | null;
  framework_preset?: string | null;
  install_cmd?: string | null;
  build_cmd?: string | null;
  start_cmd?: string | null;
  output_dir?: string | null;
  migrate_cmd?: string | null;
  seed_cmd?: string | null;
  setup_cmd?: string | null;
  port?: number | null;
  resource_profile?: ResourceProfile | null;
  preview_mode?: PreviewMode | null;
  startup_timeout_seconds?: number | null;
  loopback_forwarder?: boolean;
  backing_services?: Array<BackingServiceKind | BackingServiceConfig>;
  healthcheck?: Partial<HealthcheckConfig> | null;
  apt_pkgs?: string[];
  env_overrides?: Record<string, string>;
  services?: ServiceOverride[];
  allow_submodules?: boolean;
  allow_lfs?: boolean;
  strip_amd64_platform?: boolean;
  deploy_mode?: DeployMode | null;
  runtime?: ManualRuntime | null;
  healthcheck_path?: string | null;
  source_mode?: SourceMode | null;
}

export interface MonorepoAppCandidate {
  path: string;
  name: string;
  language: string;
  port?: number | null;
  framework?: string | null;
  start_cmd?: string | null;
}

export interface CompatibilityReport {
  repo_url: string;
  provider: string;
  owner: string;
  repo_name: string;
  branch: string;
  commit_sha?: string | null;
  tier: CompatTier;
  confidence: number;
  detected_mode: BuildMode;
  languages: string[];
  runtime_versions: Record<string, string>;
  services: ServiceSpec[];
  monorepo_apps: MonorepoAppCandidate[];
  suggested_ports: number[];
  backing_services: string[];
  hydrated_env_keys: string[];
  missing_env_keys: string[];
  has_branchbox_yml: boolean;
  has_dockerfile: boolean;
  has_compose_file: boolean;
  unsupported_reasons: string[];
  warnings: string[];
  suggested_overrides: Record<string, unknown>;
  estimated_cold_build_seconds: [number, number];
  estimated_warm_build_seconds: [number, number];
  cached: boolean;
  error_code?: string | null;
}

export interface RetrySessionRequest {
  overrides?: SessionOverrides | null;
  branches?: string[] | null;
}

export interface PrewarmResponse {
  status: string;
  prewarmed_images: string[];
  warm_pool_ready: Record<string, number>;
  details: string[];
}

export interface DetectedStack {
  mode: BuildMode;
  resource_profile: ResourceProfile;
  source:
    | "branchbox_yml"
    | "compose"
    | "dockerfile"
    | "static_html"
    | "procfile"
    | "pyproject"
    | "cargo"
    | "go_mod"
    | "heuristic";
  languages: string[];
  frameworks?: string[];
  has_mosquitto: boolean;
  has_c: boolean;
  has_go?: boolean;
  has_rust?: boolean;
  has_python: boolean;
  has_ml: boolean;
  has_node: boolean;
  preview_mode?: PreviewMode;
  runtime_versions?: Record<string, string>;
  has_compose_file?: boolean;
  compose_services_count?: number;
  static_root?: string;
  root_subdir?: string;
  dockerfile_path?: string | null;
  migrate_cmd?: string | null;
  seed_cmd?: string | null;
  declared_backing_services?: BackingServiceConfig[];
  startup_timeout_seconds?: number | null;
  loopback_forwarder?: boolean;
  primary_web_port?: number | null;
  secondary_http_port?: number | null;
  secondary_ws_port?: number | null;
  mqtt_ws_port?: number | null;
  services: ServiceSpec[];
}

export interface ServiceHealth {
  name: string;
  state: SupervisorState;
  pid?: number | null;
  uptime?: string | null;
  port?: number | null;
  port_open?: boolean | null;
  http_ok?: boolean | null;
  is_primary_web?: boolean;
  detail?: string | null;
}

export interface SecurityPosture {
  runtime: string;
  gvisor_enforced: boolean;
  network_internal: boolean;
  egress_blocked: boolean;
  read_only_rootfs: boolean;
  cap_drop_all: boolean;
  no_new_privileges: boolean;
  mem_limit: string;
  memswap_limit: string;
  nano_cpus: number;
  pids_limit: number;
  nofile_limit: number;
}

export interface ResourceMetrics {
  cpu_percent: number;
  memory_used_mb: number;
  memory_limit_mb: number;
  memory_percent: number;
  pids_current: number;
  pids_limit: number;
  oom_killed: boolean;
  updated_at: string;
}

export interface BranchInstance {
  instance_id: string;
  branch_name: string;
  branch_slug: string;
  commit_sha?: string | null;
  status: BranchStatus;
  container_id?: string | null;
  tap_container_id?: string | null;
  tap_port_map?: Record<string, number>;
  network_name: string;
  terminal_available?: boolean;
  preview_url: string;
  ws_url?: string | null;
  secondary_urls: Record<string, string>;
  detected_stack?: DetectedStack | null;
  resource_profile: ResourceProfile;
  mode: BuildMode;
  services: ServiceHealth[];
  security_posture?: SecurityPosture | null;
  resource_metrics?: ResourceMetrics | null;
  error?: string | null;
  error_code?: string | null;
  detected_upstream_port?: number | null;
  diagnostic?: DiagnosticDetail | null;
  timings?: StageTimings | null;
  backing_services?: string[];
  backing_service_status?: BackingServiceHealth[];
  effective_config_source?: string | null;
  auto_heals?: string[];
  source_type?: "git" | "upload";
  project_name?: string | null;
  upload_file_count?: number | null;
  upload_size_bytes?: number | null;
  persistent_project_id?: string | null;
  workspace_volume_name?: string | null;
}

export interface SandboxSession {
  session_id: string;
  owner_id?: string;
  source_type?: "git" | "upload";
  project_name?: string | null;
  upload_file_count?: number | null;
  upload_size_bytes?: number | null;
  persistent_project_id?: string | null;
  workspace_volume_name?: string | null;
  repo_url: string;
  owner: string;
  repo_name: string;
  base_branch: string;
  compare_branch?: string | null;
  preview_url: string;
  instances: BranchInstance[];
  status: SessionAggregateStatus;
  created_at: string;
  expires_at: string;
  max_expires_at?: string | null;
  last_activity_at?: string | null;
  extended_count?: number;
  updated_at: string;
  timings?: StageTimings | null;
  overrides_configured?: boolean;
  override_root_subdir?: string | null;
  manual_config?: ManualDeployConfig | null;
}

export interface ExtendSessionResponse {
  session_id: string;
  expires_at: string;
  max_expires_at: string;
  idle_ttl_minutes: number;
  extended_count: number;
}

export interface DiffFileSummary {
  path: string;
  status: DiffStatus;
  additions: number;
  deletions: number;
  previous_path?: string | null;
  language: string;
}

export interface DiffResponse {
  session_id: string;
  base_branch: string;
  compare_branch: string;
  source: "github_api" | "git_fallback" | "identical";
  ahead_by: number;
  behind_by: number;
  total_commits: number;
  files: DiffFileSummary[];
}

export interface DiffFileContent {
  path: string;
  base_ref: string;
  compare_ref: string;
  language: string;
  original_content: string;
  modified_content: string;
  is_binary: boolean;
  truncated: boolean;
}

export interface FieldDiff {
  path: string;
  kind: FieldDiffKind;
  base_value?: unknown;
  compare_value?: unknown;
  numeric_delta?: number | null;
  pct_delta?: number | null;
}

export interface RuntimeDeltaEvent {
  delta_id: string;
  session_id: string;
  base_branch: string;
  compare_branch: string;
  channel: TapChannel;
  method: string;
  endpoint: string;
  correlation_id?: string | null;
  base_status?: number | null;
  compare_status?: number | null;
  base_latency_ms: number;
  compare_latency_ms: number;
  latency_diff_ms: number;
  has_divergence: boolean;
  status_mismatch: boolean;
  diffs: FieldDiff[];
  base_text?: string | null;
  compare_text?: string | null;
  base_payload?: unknown;
  compare_payload?: unknown;
  ignored_keys: string[];
  timestamp: string;
}

export interface ReplayRequestPayload {
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" | "HEAD" | "OPTIONS";
  path: string;
  headers: Record<string, string>;
  body: unknown;
  target: "primary" | "api";
}

export interface StreamEnvelope<T = unknown> {
  type:
    | "log"
    | "status"
    | "service_health"
    | "runtime_delta"
    | "resource_metrics"
    | "timing"
    | "diagnostics";
  branch: string;
  service: string | null;
  timestamp: string;
  payload: T;
  seq?: number;
}

export interface SessionServicesResponse {
  session_id: string;
  status: BranchStatus;
  session_status: SessionAggregateStatus;
  mode: BuildMode;
  resource_profile: ResourceProfile;
  preview_url: string;
  secondary_urls: Record<string, string>;
  detected_stack?: DetectedStack | null;
  services: ServiceHealth[];
  instances: BranchInstance[];
}

export interface BranchInfo {
  name: string;
  commit_sha: string;
  protected: boolean;
}

export interface BranchesResponse {
  owner: string;
  repo: string;
  repo_url: string;
  default_branch: string;
  branches: BranchInfo[];
}

export interface SessionData {
  session_id: string;
  status: SessionStatus;
  preview_url: string;
  slug: string;
  repo_url: string;
  owner?: string;
  repo?: string;
  branch: string;
  commit_sha?: string | null;
  container_id?: string | null;
  error?: string | null;
  mode?: BuildMode;
  resource_profile?: ResourceProfile;
  secondary_urls?: Record<string, string>;
  detected_stack?: DetectedStack | null;
  services?: ServiceHealth[];
  created_at?: string;
  updated_at?: string;
}

export interface LogEntry {
  type: "log";
  seq: number;
  timestamp: string;
  stream: "system" | "build" | "runtime" | string;
  line: string;
  status?: SessionStatus | null;
}

export interface HealthData {
  status: string;
  redis: string;
  docker: string;
  max_concurrent_builds: number;
  sandbox_ttl_minutes: number;
  public_scheme?: string;
  base_domain?: string;
  max_active_sessions?: number;
  rate_limit_sessions_per_hour?: number;
}

export interface DemoPreset {
  id: string;
  title: string;
  description: string;
  repo_url: string;
  base_branch: string;
  compare_branch?: string | null;
  tags: string[];
}

export interface SnapshotRecord {
  snapshot_id: string;
  session_id: string;
  owner_id?: string;
  is_public?: boolean;
  expires_at?: string | null;
  repo_url: string;
  owner: string;
  repo_name: string;
  base_branch: string;
  compare_branch?: string | null;
  base_sha?: string | null;
  compare_sha?: string | null;
  detected_stack?: DetectedStack | null;
  diff_summary?: DiffResponse | null;
  deltas: RuntimeDeltaEvent[];
  services: ServiceHealth[];
  created_at: string;
}

export interface CreateSnapshotResponse {
  snapshot_id: string;
  share_url: string;
  is_public?: boolean;
  expires_at?: string | null;
  created_at: string;
}

export interface AuthConfigResponse {
  auth_required: boolean;
  public_access_enabled?: boolean;
  allow_insecure_local: boolean;
  passcode_enabled: boolean;
  preview_domain: string;
  github_oauth_enabled?: boolean;
}

export interface AuthUserResponse {
  authenticated: boolean;
  user_id: string;
  role: "user" | "admin";
  scopes: string[];
  csrf_token: string;
  token?: string | null;
  username?: string | null;
  display_name?: string | null;
  avatar_url?: string | null;
  email?: string | null;
  auth_provider?: string | null;
}

export type WorkspaceStatus =
  | "stopped"
  | "starting"
  | "running"
  | "sleeping"
  | "error";

export interface ProjectResponse {
  id: string;
  name: string;
  slug: string;
  source_type: "git" | "upload";
  repo_url?: string | null;
  default_branch: string;
  workspace_volume_name: string;
  workspace_status: WorkspaceStatus | string;
  active_session_id?: string | null;
  preview_url?: string | null;
  workspace_disk_mb?: number | null;
  workspace_quota_mb?: number | null;
  quota_warning?: boolean;
  last_error?: string | null;
  last_active_at?: string | null;
  created_at: string;
  settings?: Record<string, unknown> | null;
  secret_count?: number;
  managed_pg_enabled?: boolean;
  managed_redis_enabled?: boolean;
  deploy_mode?: DeployMode;
  auto_deploy_on_push?: boolean;
  runtime?: ManualRuntime;
  root_directory?: string;
  install_command?: string | null;
  build_command?: string | null;
  start_command?: string | null;
  output_directory?: string | null;
  dockerfile_path?: string | null;
  app_port?: number;
  healthcheck_path?: string;
  source_mode?: SourceMode;
  hosting_mode?: HostingMode;
  idle_sleep_minutes?: number;
  latest_commit_sha?: string | null;
  latest_commit_message?: string | null;
  latest_remote_sha?: string | null;
  latest_remote_commit_msg?: string | null;
  latest_commit_branch?: string | null;
  latest_commit_at?: string | null;
  services?: ProjectServiceResponse[];
  latest_deployment?: DeploymentResponse | null;
}

export interface ProjectSecretItem {
  id: string;
  key: string;
  masked_value: string;
  updated_at: string;
}

export interface ProjectSecretsResponse {
  project_id: string;
  items: ProjectSecretItem[];
}

export interface DeleteProjectResponse {
  project_id: string;
  deleted?: boolean;
  status?: string;
}

export interface GitStatusResponse {
  project_id: string;
  branch?: string | null;
  upstream?: string | null;
  ahead: number;
  behind: number;
  dirty: boolean;
  modified_count: number;
  untracked_count: number;
  staged_count: number;
  clean: boolean;
}

export type IdeLayoutMode = "preview" | "split" | "code";

export type WorkspaceEntryType = "file" | "dir";

export interface WorkspaceFileEntry {
  name: string;
  path: string;
  type: WorkspaceEntryType;
  size?: number | null;
  mtime_ms?: number | null;
  git_status?: string | null;
  has_children?: boolean;
  children?: WorkspaceFileEntry[] | null;
}

export interface WorkspaceTreeResponse {
  project_id: string;
  root_path: string;
  entries: WorkspaceFileEntry[];
  truncated: boolean;
}

export interface WorkspaceFileContentResponse {
  project_id: string;
  path: string;
  content: string | null;
  size: number;
  mtime_ms: number;
  is_binary: boolean;
  language_hint: string;
}

export interface WorkspaceFileWriteResponse {
  project_id: string;
  path: string;
  size: number;
  mtime_ms: number;
  language_hint: string;
}

export interface WorkspaceFileCreateResponse {
  project_id: string;
  path: string;
  type: WorkspaceEntryType;
  size: number;
  mtime_ms?: number | null;
}

export interface WorkspaceFileRenameResponse {
  project_id: string;
  old_path: string;
  new_path: string;
  type: WorkspaceEntryType;
}

export interface WorkspaceFileDeleteResponse {
  project_id: string;
  path: string;
  deleted: boolean;
}

export interface WorkspaceSearchMatch {
  path: string;
  line_number?: number | null;
  line_text: string;
  match_type: "filename" | "content";
}

export interface WorkspaceSearchResponse {
  project_id: string;
  query: string;
  matches: WorkspaceSearchMatch[];
  truncated: boolean;
}

export interface WorkspaceDiffResponse {
  project_id: string;
  path?: string | null;
  is_git_repo: boolean;
  diff: string;
  original_content: string | null;
  modified_content: string | null;
  is_binary: boolean;
}

export interface WsTokenResponse {
  session_id: string;
  token: string;
  scopes: string[];
  expires_at: number;
}

export interface RelaunchSnapshotResponse {
  snapshot_id: string;
  session_id: string;
  preview_url: string;
  preview_urls: string[];
  session: SandboxSession;
}

export interface RateLimitStatus {
  limit: number;
  remaining: number;
  reset_seconds: number;
  active_sessions: number;
  max_active_sessions: number;
  bypassed: boolean;
}

export function getApiHttpBase(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (configured) {
    return configured.replace(/\/+$/, "");
  }
  if (typeof window === "undefined") {
    return (
      process.env.ORCHESTRATOR_INTERNAL_URL?.trim().replace(/\/+$/, "") ||
      "http://127.0.0.1:8000"
    );
  }
  // Always use same-origin in the browser:
  // - Behind Traefik (:80/:443), Traefik routes /health and /api/* directly to orchestrator.
  // - On direct Next.js (:3001/:3000), Next.js Route Handlers proxy /health and /api/* to orchestrator.
  return "";
}

export function getApiWsBase(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (configured) {
    return configured
      .replace(/\/+$/, "")
      .replace(/^https:/, "wss:")
      .replace(/^http:/, "ws:");
  }
  if (typeof window === "undefined") {
    return "ws://127.0.0.1:8000";
  }
  const { protocol, hostname, host, port } = window.location;
  const wsProto = protocol === "https:" ? "wss:" : "ws:";
  const isDirectNextLocal =
    (hostname === "localhost" || hostname === "127.0.0.1") &&
    (port === "3000" || port === "3001" || port === "3002");
  if (isDirectNextLocal && wsProto === "ws:") {
    return `${wsProto}//${hostname}:8000`;
  }
  return `${wsProto}//${host}`;
}

export async function readApiJson<T = Record<string, unknown>>(
  res: Response,
  fallbackError = `Request failed (HTTP ${res.status})`
): Promise<T> {
  const raw = await res.text();
  let parsed: unknown = null;
  if (raw) {
    try {
      parsed = JSON.parse(raw);
    } catch {
      const preview = raw.replace(/\s+/g, " ").trim().slice(0, 140);
      if (!res.ok) {
        throw new Error(preview ? `${fallbackError}: ${preview}` : fallbackError);
      }
      throw new Error(`Unexpected non-JSON response from server: ${preview}`);
    }
  }
  if (!res.ok) {
    const detail =
      parsed &&
      typeof parsed === "object" &&
      "detail" in parsed &&
      typeof (parsed as { detail?: unknown }).detail === "string"
        ? (parsed as { detail: string }).detail
        : "";
    throw new Error(detail || fallbackError);
  }
  return (parsed ?? {}) as T;
}

export function statusBadgeStyle(status: SessionStatus | SessionAggregateStatus): string {
  switch (status) {
    case "running":
      return "border-[#0891B2] bg-[#0891B2]/10 text-[#0891B2]";
    case "queued":
    case "cloning":
    case "building":
    case "starting":
    case "initializing":
    case "partial":
      return "border-[#0891B2]/40 bg-[#F4F4F5] text-[#0891B2]";
    case "failed":
      return "border-[#DC2626]/40 bg-[#FEF2F2] text-[#B91C1C]";
    case "stopped":
    default:
      return "border-[#E4E4E7] bg-[#F4F4F5] text-[#52525B]";
  }
}

export type ServiceType = "web" | "static" | "worker";

export type DeploymentStatus =
  | "pending"
  | "building"
  | "starting"
  | "live"
  | "sleeping"
  | "stopped"
  | "failed";

export type DeploymentReleaseStatus =
  | "building"
  | "starting"
  | "live"
  | "superseded"
  | "stopped"
  | "failed";

export interface ProjectServiceInput {
  name: string;
  root_dir?: string;
  service_type?: ServiceType;
  route_prefix?: string | null;
  framework_preset?: string | null;
  install_cmd?: string | null;
  build_cmd?: string | null;
  start_cmd?: string | null;
  output_dir?: string | null;
  release_command?: string | null;
  detected_port?: number | null;
  sort_order?: number;
}

export interface ProjectServiceResponse {
  id: string;
  project_id: string;
  name: string;
  root_dir: string;
  service_type: ServiceType;
  route_prefix?: string | null;
  framework_preset?: string | null;
  install_cmd?: string | null;
  build_cmd?: string | null;
  start_cmd?: string | null;
  output_dir?: string | null;
  release_command?: string | null;
  detected_port?: number | null;
  sort_order: number;
}

export interface InspectedServiceItem {
  name: string;
  root_dir: string;
  service_type: ServiceType;
  route_prefix?: string | null;
  framework: string;
  package_manager?: string | null;
  install_cmd: string;
  build_cmd: string;
  start_cmd: string;
  output_dir: string;
  release_command?: string | null;
  detected_port?: number | null;
}

export interface DeploymentReleaseServiceState {
  name: string;
  service_type: ServiceType;
  root_dir: string;
  route_prefix?: string | null;
  content_hash: string;
  image_ref: string;
  static_path?: string | null;
  port?: number | null;
  reused_cached: boolean;
  status: string;
}

export interface DeploymentReleaseResponse {
  id: string;
  deployment_id: string;
  project_id: string;
  version: number;
  commit_sha?: string | null;
  image_ref: string;
  status: DeploymentReleaseStatus;
  container_id?: string | null;
  network_name?: string | null;
  port?: number | null;
  build_duration_ms?: number | null;
  diagnostic?: DiagnosticDetail | null;
  error?: string | null;
  branch?: string | null;
  commit_message?: string | null;
  trigger_type?: string;
  build_stage?: string;
  static_path?: string | null;
  logs_tail?: string[];
  services?: DeploymentReleaseServiceState[];
  created_at: string;
  deployed_at?: string | null;
}

export interface DeploymentResponse {
  id: string;
  project_id: string;
  subdomain: string;
  domain: string;
  url: string;
  image_ref: string;
  service_type?: ServiceType;
  status: DeploymentStatus;
  active_release_id?: string | null;
  scale_to_zero: boolean;
  idle_timeout_seconds: number;
  memory_limit_mb: number;
  cpu_limit: number;
  data_volume_name?: string | null;
  detected_port?: number | null;
  last_error?: string | null;
  auto_deploy?: boolean;
  branch?: string | null;
  root_dir?: string;
  framework_preset?: string | null;
  install_cmd?: string | null;
  build_cmd?: string | null;
  start_cmd?: string | null;
  output_dir?: string | null;
  release_command?: string | null;
  deploy_mode?: DeployMode;
  runtime?: ManualRuntime;
  dockerfile_path?: string | null;
  app_port?: number;
  healthcheck_path?: string;
  source_mode?: SourceMode;
  hosting_mode?: HostingMode;
  idle_sleep_minutes?: number;
  managed_pg_enabled?: boolean;
  managed_redis_enabled?: boolean;
  services?: ProjectServiceResponse[];
  created_at: string;
  updated_at: string;
  releases: DeploymentReleaseResponse[];
}

export interface SubdomainCheckResponse {
  subdomain: string;
  available: boolean;
  domain: string;
  reason?: string | null;
}

export interface DeploymentDetailResponse {
  deployment: DeploymentResponse;
  release: DeploymentReleaseResponse;
  logs: string[];
}

export interface DeploymentStreamEvent {
  type: "snapshot" | "line" | "stage" | "done";
  release_id: string;
  deployment_id: string;
  stage?: string;
  status?: string | null;
  line?: string | null;
  logs?: string[];
  error?: string | null;
  diagnostic?: DiagnosticDetail | null;
  done?: boolean;
}

export interface ProjectDeploymentsResponse {
  project_id: string;
  deploy_base_domain: string;
  deployment?: DeploymentResponse | null;
}

export interface DeleteDeploymentResponse {
  project_id: string;
  deployment_id?: string | null;
  deleted: boolean;
  message: string;
}

export interface CustomDomainResponse {
  id: string;
  project_id: string;
  domain: string;
  verification_token: string;
  txt_record_name: string;
  txt_record_value: string;
  cname_target: string;
  verified: boolean;
  verified_at?: string | null;
  last_checked_at?: string | null;
  last_error?: string | null;
  created_at: string;
  updated_at: string;
}

export interface CustomDomainListResponse {
  project_id: string;
  domains: CustomDomainResponse[];
}

export interface CustomDomainVerifyResponse {
  domain: CustomDomainResponse;
  verified: boolean;
  matched_by: "cname" | "txt" | "none";
  message: string;
}

export interface DeleteCustomDomainResponse {
  project_id: string;
  domain_id: string;
  deleted: boolean;
  message: string;
}

export interface DeploymentMetricsResponse {
  project_id: string;
  deployment_id: string;
  status: DeploymentStatus;
  active_release_id?: string | null;
  version?: number | null;
  container_status: string;
  started_at?: string | null;
  uptime_seconds: number;
  restart_count: number;
  oom_killed: boolean;
  exit_code?: number | null;
  crash_reason?: string | null;
  memory_usage_bytes: number;
  memory_limit_bytes: number;
  memory_percent: number;
  cpu_percent: number;
  pids: number;
  last_error?: string | null;
}

export interface DeploymentLogsResponse {
  project_id: string;
  deployment_id: string;
  release_id?: string | null;
  container_name?: string | null;
  status: DeploymentStatus;
  lines: string[];
}

export interface GitHubRepoItem {
  id: number;
  full_name: string;
  owner: string;
  name: string;
  private: boolean;
  default_branch: string;
  language?: string | null;
  description?: string | null;
  pushed_at?: string | null;
  html_url: string;
  installation_id?: number | null;
  from_installation: boolean;
  permissions: Record<string, boolean>;
}

export interface GitHubRepoListResponse {
  items: GitHubRepoItem[];
  owners: string[];
  total: number;
  cached: boolean;
  install_url: string;
}

export interface GitHubInstallUrlResponse {
  url: string;
  configured: boolean;
  app_slug?: string | null;
}

export interface GitHubInspectRootCandidate {
  path: string;
  label: string;
  framework?: string | null;
}

export interface GitHubInspectEnvVarHint {
  key: string;
  required: boolean;
  is_secret: boolean;
  source: string;
}

export interface PreflightWarningItem {
  kind:
    | "missing_env"
    | "localhost_url"
    | "arm64_platform"
    | "cuda_package"
    | "info";
  severity: "warning" | "error" | "info";
  message: string;
  file?: string | null;
  line?: number | null;
  snippet?: string | null;
  key?: string | null;
}

export interface GitHubInspectResponse {
  full_name: string;
  owner: string;
  name: string;
  private: boolean;
  html_url: string;
  clone_url: string;
  default_branch: string;
  branch: string;
  branches: string[];
  root_dir: string;
  candidate_roots: GitHubInspectRootCandidate[];
  framework: string;
  service_type?: ServiceType;
  package_manager: string;
  install_cmd: string;
  build_cmd: string;
  start_cmd: string;
  output_dir: string;
  suggested_subdomain: string;
  env_example_keys: GitHubInspectEnvVarHint[];
  missing_env_vars?: GitHubInspectEnvVarHint[];
  preflight_warnings?: PreflightWarningItem[];
  uses_sqlite?: boolean;
  has_amd64_platform?: boolean;
  has_prisma: boolean;
  has_dockerfile: boolean;
  needs_postgres?: boolean;
  needs_redis?: boolean;
  detected_release_command?: string | null;
  compose_detected?: boolean;
  services?: InspectedServiceItem[];
}

export interface ApiTokenItem {
  id: string;
  name: string;
  prefix: string;
  created_at: string;
  last_used_at?: string | null;
  is_revoked: boolean;
}

export interface ApiTokenCreateResponse {
  token: string;
  item: ApiTokenItem;
}

export interface ApiTokenListResponse {
  items: ApiTokenItem[];
}
