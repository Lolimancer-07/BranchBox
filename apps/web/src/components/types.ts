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

export type ResourceProfile = "standard" | "polyglot_ml";
export type BuildMode =
  | "nixpacks"
  | "polyglot_supervisor"
  | "native_dockerfile"
  | "static_html"
  | "recipe";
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

export interface DetectedStack {
  mode: BuildMode;
  resource_profile: ResourceProfile;
  source:
    | "branchbox_yml"
    | "dockerfile"
    | "static_html"
    | "procfile"
    | "pyproject"
    | "cargo"
    | "go_mod"
    | "heuristic";
  languages: string[];
  has_mosquitto: boolean;
  has_c: boolean;
  has_go?: boolean;
  has_rust?: boolean;
  has_python: boolean;
  has_ml: boolean;
  has_node: boolean;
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
}

export interface SandboxSession {
  session_id: string;
  owner_id?: string;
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
  type: "log" | "status" | "service_health" | "runtime_delta" | "resource_metrics";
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
  allow_insecure_local: boolean;
  passcode_enabled: boolean;
  preview_domain: string;
}

export interface AuthUserResponse {
  authenticated: boolean;
  user_id: string;
  role: "user" | "admin";
  scopes: string[];
  csrf_token: string;
  token?: string | null;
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
