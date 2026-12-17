import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ProjectDeploymentsModal from "../components/ProjectDeploymentsModal";
import { WorkspaceTopBar } from "../components/WorkspaceTopBar";
import type {
  CustomDomainResponse,
  DeploymentLogsResponse,
  DeploymentMetricsResponse,
  DeploymentResponse,
  ProjectResponse,
  SandboxSession,
} from "../components/types";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useParams: () => ({ id: "sess-1" }),
  useSearchParams: () => new URLSearchParams(),
}));

const sampleDeployment: DeploymentResponse = {
  id: "dep-1",
  project_id: "proj-1",
  subdomain: "demo-app",
  domain: "demo-app.apps.branchbox.localtest.me",
  url: "http://demo-app.apps.branchbox.localtest.me",
  image_ref: "branchbox-registry:5000/deploy-proj-1:v2",
  status: "live",
  active_release_id: "rel-2",
  scale_to_zero: true,
  idle_timeout_seconds: 900,
  memory_limit_mb: 512,
  cpu_limit: 1.0,
  data_volume_name: "branchbox-data-proj-1",
  detected_port: 3000,
  last_error: null,
  created_at: "2026-12-09T10:00:00Z",
  updated_at: "2026-12-09T10:05:00Z",
  releases: [
    {
      id: "rel-2",
      deployment_id: "dep-1",
      project_id: "proj-1",
      version: 2,
      commit_sha: "abc1234",
      image_ref: "branchbox-registry:5000/deploy-proj-1:v2",
      status: "live",
      port: 3000,
      build_duration_ms: 4200,
      created_at: "2026-12-09T10:05:00Z",
    },
    {
      id: "rel-1",
      deployment_id: "dep-1",
      project_id: "proj-1",
      version: 1,
      commit_sha: "def5678",
      image_ref: "branchbox-registry:5000/deploy-proj-1:v1",
      status: "superseded",
      port: 3000,
      build_duration_ms: 5100,
      created_at: "2026-12-09T10:00:00Z",
    },
  ],
};

const sampleDomain: CustomDomainResponse = {
  id: "dom-1",
  project_id: "proj-1",
  domain: "app.example.com",
  verification_token: "branchbox-verify=tok123",
  txt_record_name: "_branchbox.app.example.com",
  txt_record_value: "branchbox-verify=tok123",
  cname_target: "demo-app.apps.branchbox.localtest.me",
  verified: false,
  created_at: "2026-12-09T10:00:00Z",
  updated_at: "2026-12-09T10:00:00Z",
};

const sampleMetrics: DeploymentMetricsResponse = {
  project_id: "proj-1",
  deployment_id: "dep-1",
  status: "live",
  active_release_id: "rel-2",
  version: 2,
  container_status: "running",
  uptime_seconds: 185,
  restart_count: 1,
  oom_killed: false,
  exit_code: 0,
  crash_reason: null,
  memory_usage_bytes: 128 * 1024 * 1024,
  memory_limit_bytes: 512 * 1024 * 1024,
  memory_percent: 25.0,
  cpu_percent: 12.5,
  pids: 9,
  last_error: null,
};

const sampleLogs: DeploymentLogsResponse = {
  project_id: "proj-1",
  deployment_id: "dep-1",
  release_id: "rel-2",
  container_name: "branchbox-deploy-proj-1-rel-2",
  status: "live",
  lines: ["2026-12-09T10:05:00Z Next.js production server listening on :3000"],
};

const clientMocks = vi.hoisted(() => ({
  getProject: vi.fn().mockResolvedValue(null),
  updateProject: vi.fn(),
  getProjectDeployment: vi.fn(),
  triggerProjectDeploy: vi.fn(),
  rollbackProjectDeployment: vi.fn(),
  stopProjectDeployment: vi.fn(),
  restartProjectDeployment: vi.fn(),
  deleteProjectDeployment: vi.fn(),
  updateProjectDeploymentSettings: vi.fn(),
  listCustomDomains: vi.fn(),
  addCustomDomain: vi.fn(),
  verifyCustomDomain: vi.fn(),
  deleteCustomDomain: vi.fn(),
  getDeploymentMetrics: vi.fn(),
  getDeploymentLogs: vi.fn(),
  isGitHubAccountUser: vi.fn(() => true),
}));

vi.mock("../lib/projects-client", () => clientMocks);

describe("Track 3 Phase 4 Deployments UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    clientMocks.getProjectDeployment.mockResolvedValue({
      project_id: "proj-1",
      deploy_base_domain: "apps.branchbox.localtest.me",
      deployment: sampleDeployment,
    });
    clientMocks.listCustomDomains.mockResolvedValue({
      project_id: "proj-1",
      domains: [sampleDomain],
    });
    clientMocks.verifyCustomDomain.mockResolvedValue({
      domain: { ...sampleDomain, verified: true },
      verified: true,
      matched_by: "cname",
      message: "Verified custom domain 'app.example.com' via CNAME.",
    });
    clientMocks.rollbackProjectDeployment.mockResolvedValue({
      ...sampleDeployment,
      active_release_id: "rel-1",
    });
    clientMocks.updateProjectDeploymentSettings.mockResolvedValue({
      ...sampleDeployment,
      scale_to_zero: false,
      idle_timeout_seconds: 900,
    });
    clientMocks.getDeploymentMetrics.mockResolvedValue(sampleMetrics);
    clientMocks.getDeploymentLogs.mockResolvedValue(sampleLogs);
  });

  afterEach(() => {
    cleanup();
  });

  it("renders Deploy button in WorkspaceTopBar for persistent projects", () => {
    const onOpenDeployments = vi.fn();
    const project: ProjectResponse = {
      id: "proj-1",
      name: "demo-app",
      slug: "demo-app",
      source_type: "git",
      repo_url: "https://github.com/octocat/demo-app",
      default_branch: "main",
      workspace_volume_name: "branchbox-ws-proj-1",
      workspace_status: "running",
      created_at: "2026-12-09T10:00:00Z",
      last_active_at: "2026-12-09T10:00:00Z",
      secret_count: 0,
    };
    const session: SandboxSession = {
      session_id: "sess-1",
      repo_url: "https://github.com/octocat/demo-app",
      owner: "octocat",
      repo_name: "demo-app",
      base_branch: "main",
      preview_url: "http://main--demo.branchbox.localtest.me",
      status: "running",
      created_at: "2026-12-09T10:00:00Z",
      expires_at: "2026-12-09T11:00:00Z",
      updated_at: "2026-12-09T10:00:00Z",
      instances: [],
    };

    render(
      <WorkspaceTopBar
        sessionId="sess-1"
        session={session}
        activeCompareRef={null}
        isMultiBranch={false}
        showCompareTabs={false}
        viewMode="split"
        onViewModeChange={vi.fn()}
        unreadDivergences={0}
        compareOpen={false}
        onToggleCompare={vi.fn()}
        onLaunchSideBySide={vi.fn(async () => {})}
        compareActionLoading={false}
        onExtendSession={vi.fn(async () => {})}
        onStopSession={vi.fn(async () => {})}
        onExitRepo={vi.fn(async () => {})}
        onOpenNewRepo={vi.fn()}
        onManualRefresh={vi.fn(async () => {})}
        isStopping={false}
        isExiting={false}
        isRefreshing={false}
        viewport="full"
        onViewportChange={vi.fn()}
        project={project}
        onOpenDeployments={onOpenDeployments}
      />
    );

    const deployBtn = screen.getByRole("button", { name: /deploy/i });
    fireEvent.click(deployBtn);
    expect(onOpenDeployments).toHaveBeenCalledTimes(1);
  });

  it("manages releases, custom domain verification, scale mode, metrics, and logs", async () => {
    render(
      <ProjectDeploymentsModal
        projectId="proj-1"
        projectName="demo-app"
        defaultBranch="main"
        isOpen={true}
        onClose={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/v2/i)).toBeTruthy();
      expect(screen.getByText(/v1/i)).toBeTruthy();
    });

    // One-click rollback on superseded v1
    fireEvent.click(screen.getByRole("button", { name: /rollback/i }));
    await waitFor(() => {
      expect(clientMocks.rollbackProjectDeployment).toHaveBeenCalledWith("proj-1", "rel-1");
    });

    // Switch to Always-On
    fireEvent.click(screen.getByRole("button", { name: /always-on/i }));
    await waitFor(() => {
      expect(clientMocks.updateProjectDeploymentSettings).toHaveBeenCalledWith("proj-1", {
        scale_to_zero: false,
        idle_timeout_seconds: 900,
      });
    });

    // Custom Domains tab + Verify DNS
    fireEvent.click(screen.getByRole("button", { name: /custom domains/i }));
    await waitFor(() => {
      expect(screen.getAllByText("app.example.com").length).toBeGreaterThan(0);
    });
    fireEvent.click(screen.getByRole("button", { name: /verify dns/i }));
    await waitFor(() => {
      expect(clientMocks.verifyCustomDomain).toHaveBeenCalledWith("proj-1", "dom-1");
    });

    // Metrics & Logs tab
    fireEvent.click(screen.getByRole("button", { name: /metrics & logs/i }));
    await waitFor(() => {
      expect(screen.getByText("12.5%")).toBeTruthy();
      expect(screen.getByText(/128\.0 MB/i)).toBeTruthy();
      expect(screen.getByText(/Next\.js production server listening on :3000/i)).toBeTruthy();
    });
  });

  it("refreshes failed releases on deploy error and shows collapsible build log excerpt", async () => {
    const failedDeployment: DeploymentResponse = {
      ...sampleDeployment,
      status: "failed",
      last_error: "Type error: Cannot find name 'BrokenProp' in src/app/page.tsx",
      releases: [
        {
          id: "rel-fail-3",
          deployment_id: "dep-1",
          project_id: "proj-1",
          version: 3,
          commit_sha: "bad1234",
          image_ref: "branchbox-registry:5000/deploy-proj-1:v3",
          status: "failed",
          error: "Type error: Cannot find name 'BrokenProp' in src/app/page.tsx",
          diagnostic: {
            error_code: "typescript_error",
            failing_stage: "build",
            category: "user_actionable",
            summary: "Type error: Cannot find name 'BrokenProp' in src/app/page.tsx",
            suggested_action: "Fix TypeScript error in src/app/page.tsx",
            retryable_with_overrides: false,
            log_tail: [
              "#14 [build 1/1] RUN node /opt/branchbox/bb_node_build.mjs",
              "#14 4.12 ./src/app/page.tsx:12:5",
              "#14 4.12 Type error: Cannot find name 'BrokenProp'.",
            ],
          },
          created_at: "2026-12-09T10:10:00Z",
        },
        ...sampleDeployment.releases,
      ],
    };

    clientMocks.getProjectDeployment
      .mockResolvedValueOnce({
        project_id: "proj-1",
        deploy_base_domain: "apps.branchbox.localtest.me",
        deployment: sampleDeployment,
      })
      .mockResolvedValueOnce({
        project_id: "proj-1",
        deploy_base_domain: "apps.branchbox.localtest.me",
        deployment: failedDeployment,
      });
    clientMocks.triggerProjectDeploy.mockRejectedValueOnce(
      new Error("Type error: Cannot find name 'BrokenProp' in src/app/page.tsx")
    );

    render(
      <ProjectDeploymentsModal
        projectId="proj-1"
        projectName="demo-app"
        defaultBranch="main"
        isOpen={true}
        onClose={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/v2/i)).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /^redeploy$/i }));

    await waitFor(() => {
      expect(screen.getByText(/v3/i)).toBeTruthy();
      expect(screen.getByText(/Fix TypeScript error in src\/app\/page\.tsx/i)).toBeTruthy();
      expect(screen.getByText(/Hide build log excerpt/i)).toBeTruthy();
      expect(screen.getByText(/Type error: Cannot find name 'BrokenProp'\./i)).toBeTruthy();
    });

    // Toggle collapse
    fireEvent.click(screen.getByRole("button", { name: /hide build log excerpt/i }));
    await waitFor(() => {
      expect(screen.getByText(/View build log excerpt \(3 lines\)/i)).toBeTruthy();
    });
  });
});
