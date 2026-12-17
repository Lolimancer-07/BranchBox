import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import NewDeployConfigurator from "../components/NewDeployConfigurator";
import {
  OverridesEditor,
  createEmptyOverridesDraft,
  serializeOverridesDraft,
} from "../components/OverridesEditor";
import ProjectsDashboard from "../components/ProjectsDashboard";
import ProjectOverviewView from "../components/ProjectOverviewView";
import { RepoForm } from "../components/RepoForm";
import type {
  AuthUserResponse,
  GitHubInspectResponse,
  ProjectResponse,
} from "../components/types";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const mocks = vi.hoisted(() => ({
  createGitProject: vi.fn(),
  updateProject: vi.fn(),
  triggerProjectDeploy: vi.fn(),
  inspectGitHubRepo: vi.fn(),
  checkSubdomainAvailability: vi.fn(),
  listProjects: vi.fn(),
  getProject: vi.fn(),
  getProjectDeployment: vi.fn(),
  listCustomDomains: vi.fn(),
  listGitHubRepos: vi.fn(),
}));

vi.mock("../lib/projects-client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/projects-client")>();
  return {
    ...actual,
    createGitProject: mocks.createGitProject,
    updateProject: mocks.updateProject,
    triggerProjectDeploy: mocks.triggerProjectDeploy,
    inspectGitHubRepo: mocks.inspectGitHubRepo,
    checkSubdomainAvailability: mocks.checkSubdomainAvailability,
    listProjects: mocks.listProjects,
    getProject: mocks.getProject,
    getProjectDeployment: mocks.getProjectDeployment,
    listCustomDomains: mocks.listCustomDomains,
    listGitHubRepos: mocks.listGitHubRepos,
  };
});

const TEST_USER: AuthUserResponse = {
  authenticated: true,
  auth_provider: "github",
  user_id: "usr-1",
  username: "devuser",
  display_name: "Dev User",
  role: "user",
  scopes: ["sessions", "terminal"],
  csrf_token: "csrf-test",
};

const SAMPLE_INSPECT: GitHubInspectResponse = {
  full_name: "devuser/api-service",
  owner: "devuser",
  name: "api-service",
  private: false,
  html_url: "https://github.com/devuser/api-service",
  clone_url: "https://github.com/devuser/api-service.git",
  default_branch: "main",
  branch: "main",
  branches: ["main", "develop"],
  root_dir: ".",
  candidate_roots: [{ path: ".", label: "Repository Root (.)", framework: "fastapi" }],
  framework: "fastapi",
  package_manager: "pip",
  install_cmd: "pip install -r requirements.txt",
  build_cmd: "",
  start_cmd: "uvicorn main:app --host 0.0.0.0 --port $PORT",
  output_dir: "",
  suggested_subdomain: "api-service",
  env_example_keys: [],
  has_prisma: false,
  has_dockerfile: false,
};

const SAMPLE_PROJECT: ProjectResponse = {
  id: "proj-m1",
  name: "api-service",
  slug: "api-service-1",
  source_type: "git",
  repo_url: "https://github.com/devuser/api-service",
  default_branch: "main",
  workspace_volume_name: "branchbox-ws-m1",
  workspace_status: "stopped",
  created_at: new Date().toISOString(),
  last_active_at: new Date().toISOString(),
  deploy_mode: "manual",
  auto_deploy_on_push: false,
  runtime: "python312",
  root_directory: ".",
  install_command: "pip install -r requirements.txt",
  start_command: "uvicorn main:app --host 0.0.0.0 --port $PORT",
  dockerfile_path: "Dockerfile",
  app_port: 8000,
  healthcheck_path: "/health",
  latest_commit_sha: "deadbeef9876",
  latest_commit_message: "feat: add manual deploy endpoint",
};

describe("Manual Deploy Mode Frontend", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.inspectGitHubRepo.mockResolvedValue(SAMPLE_INSPECT);
    mocks.checkSubdomainAvailability.mockResolvedValue({
      subdomain: "api-service",
      available: true,
      domain: "api-service.branchbox.tech",
      reason: null,
    });
    mocks.createGitProject.mockResolvedValue(SAMPLE_PROJECT);
    mocks.updateProject.mockResolvedValue({
      ...SAMPLE_PROJECT,
      start_command: "gunicorn app:app --bind 0.0.0.0:$PORT",
    });
    mocks.triggerProjectDeploy.mockResolvedValue({
      id: "dep-m1",
      project_id: "proj-m1",
      subdomain: "api-service",
      domain: "api-service.branchbox.tech",
      url: "https://api-service.branchbox.tech",
      image_ref: "branchbox-registry:5000/deploy-proj-m1:v1",
      status: "live",
      scale_to_zero: true,
      idle_timeout_seconds: 900,
      memory_limit_mb: 512,
      cpu_limit: 1,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      releases: [],
    });
    mocks.listProjects.mockResolvedValue([SAMPLE_PROJECT]);
    mocks.getProject.mockResolvedValue(SAMPLE_PROJECT);
    mocks.getProjectDeployment.mockResolvedValue({
      project_id: "proj-m1",
      deploy_base_domain: "branchbox.tech",
      deployment: null,
    });
    mocks.listCustomDomains.mockResolvedValue({ project_id: "proj-m1", domains: [] });
    mocks.listGitHubRepos.mockResolvedValue({
      items: [],
      owners: [],
      total: 0,
      cached: false,
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("enforces 100% Manual mode on /new with 8 presets, zero Auto-Detect, and Save Project skips deploy build", async () => {
    const onNavigate = vi.fn();
    render(
      <NewDeployConfigurator
        user={TEST_USER}
        onLogout={vi.fn()}
        initialRepo="devuser/api-service"
        initialInspect={SAMPLE_INSPECT}
        onNavigate={onNavigate}
      />
    );

    expect(screen.getByText("Deterministic Manual Mode")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /auto-detect/i })).toBeNull();
    expect(screen.queryByLabelText(/Auto-deploy on Git push/i)).toBeNull();

    // Click Vite / Static preset chip and verify editable fields populate cleanly
    fireEvent.click(screen.getByRole("button", { name: "Vite / Static" }));
    expect((screen.getByLabelText(/Runtime/i) as HTMLSelectElement).value).toBe("static");
    expect((screen.getByLabelText(/Output Directory/i) as HTMLInputElement).value).toBe("dist");

    // Switch to FastAPI preset and save project without deploying
    fireEvent.click(screen.getByRole("button", { name: "FastAPI" }));
    expect((screen.getByLabelText(/Runtime/i) as HTMLSelectElement).value).toBe("python312");
    expect((screen.getByLabelText(/Start Command/i) as HTMLInputElement).value).toContain("uvicorn");

    fireEvent.click(screen.getByRole("button", { name: /Save Project/i }));
    await waitFor(() => {
      expect(mocks.createGitProject).toHaveBeenCalledWith(
        expect.objectContaining({
          deployMode: "manual",
          autoDeployOnPush: false,
          runtime: "python312",
          appPort: 3000,
          deployImmediately: false,
          manualConfig: expect.objectContaining({
            deploy_mode: "manual",
            runtime: "python312",
          }),
        })
      );
      expect(mocks.triggerProjectDeploy).not.toHaveBeenCalled();
      expect(onNavigate).toHaveBeenCalledWith("/projects/proj-m1");
    });
  });

  it("shows New commit available + Deploy Now on Dashboard and saves Manual Config via PATCH", async () => {
    render(
      <ProjectsDashboard
        user={TEST_USER}
        onLogout={vi.fn()}
        initialProjects={[SAMPLE_PROJECT]}
      />
    );

    expect(screen.getByText("Manual · python312")).toBeTruthy();
    expect(screen.getByText(/New commit available/i)).toBeTruthy();
    expect(screen.getByText(/@deadbee/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Deploy Now/i }));

    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /Settings/i }));
    expect(screen.queryByRole("button", { name: /auto-detect/i })).toBeNull();
    fireEvent.change(screen.getByLabelText(/Start Command/i), {
      target: { value: "gunicorn app:app --bind 0.0.0.0:$PORT" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save Config/i }));

    await waitFor(() => {
      expect(mocks.updateProject).toHaveBeenCalledWith(
        "proj-m1",
        expect.objectContaining({
          deploy_mode: "manual",
          runtime: "python312",
          start_command: "gunicorn app:app --bind 0.0.0.0:$PORT",
          auto_deploy_on_push: false,
          manual_config: expect.objectContaining({
            runtime: "python312",
            start_command: "gunicorn app:app --bind 0.0.0.0:$PORT",
          }),
        })
      );
    });
  });

  it("renders /projects/[id] overview with non-blocking remote commit banner, inline validation, and manual Deploy Now", async () => {
    const onNavigate = vi.fn();
    mocks.triggerProjectDeploy.mockResolvedValue({
      id: "dep-m1",
      project_id: "proj-m1",
      subdomain: "api-service",
      domain: "api-service.branchbox.tech",
      url: "https://api-service.branchbox.tech",
      image_ref: "branchbox-registry:5000/deploy-proj-m1:v2",
      status: "building",
      scale_to_zero: true,
      idle_timeout_seconds: 900,
      memory_limit_mb: 512,
      cpu_limit: 1,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      releases: [
        {
          id: "rel-ov-2",
          deployment_id: "dep-m1",
          project_id: "proj-m1",
          version: 2,
          image_ref: "branchbox-registry:5000/deploy-proj-m1:v2",
          status: "building",
          created_at: new Date().toISOString(),
        },
      ],
    });

    render(
      <ProjectOverviewView
        user={TEST_USER}
        onLogout={vi.fn()}
        projectId="proj-m1"
        initialProject={{
          ...SAMPLE_PROJECT,
          latest_remote_sha: "cafebabe987654",
          latest_remote_commit_msg: "feat: remote commit ready",
        }}
        initialDeployment={null}
        onNavigate={onNavigate}
      />
    );

    expect(screen.getByText(/New commit on GitHub — click Deploy Now/i)).toBeTruthy();
    expect(screen.getByText(/@cafebab/i)).toBeTruthy();
    expect(screen.getByText(/feat: remote commit ready/i)).toBeTruthy();
    expect(mocks.triggerProjectDeploy).not.toHaveBeenCalled();

    // Clearing Start Command shows inline validation and blocks Deploy Now
    const startInput = screen.getByLabelText(/Start Command/i) as HTMLInputElement;
    fireEvent.change(startInput, { target: { value: "" } });
    expect(screen.getByText(/Start command is required/i)).toBeTruthy();

    fireEvent.change(startInput, { target: { value: "uvicorn main:app --host 0.0.0.0 --port $PORT" } });
    const deployBtns = screen.getAllByRole("button", { name: /Deploy Now/i });
    fireEvent.click(deployBtns[0]);

    await waitFor(() => {
      expect(mocks.triggerProjectDeploy).toHaveBeenCalledWith(
        "proj-m1",
        expect.objectContaining({
          deploy_mode: "manual",
          auto_deploy: false,
          auto_deploy_on_push: false,
          manual_config: expect.objectContaining({
            deploy_mode: "manual",
            runtime: "python312",
          }),
        })
      );
      expect(onNavigate).toHaveBeenCalledWith("/projects/proj-m1/deployments/rel-ov-2");
    });
  });

  it("blocks blank start_command inline inside RepoForm sandbox manual config", () => {
    render(<RepoForm onSessionCreated={vi.fn()} />);

    fireEvent.click(screen.getByText(/Manual Config/i));
    const startInput = screen.getByLabelText(/Start Command/i);
    fireEvent.change(startInput, { target: { value: "" } });
    expect(screen.getByText(/Start command is required/i)).toBeTruthy();
  });

  it("supports Manual mode bypass fields in OverridesEditor with no Auto-detect options", () => {
    const initialDraft = createEmptyOverridesDraft({
      deploy_mode: "manual",
      runtime: "python312",
      healthcheck_path: "/health",
      start_cmd: "uvicorn main:app --host 0.0.0.0 --port 8000",
    });
    const onChange = vi.fn();
    render(<OverridesEditor draft={initialDraft} onChange={onChange} />);

    expect((screen.getByLabelText("Override deploy mode") as HTMLSelectElement).value).toBe("manual");
    expect(screen.queryByRole("option", { name: /auto-detect/i })).toBeNull();
    expect((screen.getByLabelText("Override manual runtime") as HTMLSelectElement).value).toBe("python312");

    const serialized = serializeOverridesDraft(initialDraft);
    expect(serialized.error).toBeNull();
    expect(serialized.overrides).toMatchObject({
      deploy_mode: "manual",
      runtime: "python312",
      healthcheck_path: "/health",
      start_cmd: "uvicorn main:app --host 0.0.0.0 --port 8000",
    });
  });
});
