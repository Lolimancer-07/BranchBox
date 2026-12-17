import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const pushMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: pushMock,
    replace: vi.fn(),
  }),
  useSearchParams: () => new URLSearchParams(),
  useParams: () => ({ id: "proj-1", deployId: "rel-1" }),
}));

const projectsClientMocks = vi.hoisted(() => ({
  listGitHubRepos: vi.fn(),
  inspectGitHubRepo: vi.fn(),
  checkSubdomainAvailability: vi.fn(),
  createGitProject: vi.fn(),
  triggerProjectDeploy: vi.fn(),
  wakeProject: vi.fn(),
  getDeploymentDetail: vi.fn(),
  promoteDeployment: vi.fn(),
  subscribeDeploymentStream: vi.fn(),
  updateProjectDeploymentSettings: vi.fn(),
  getProject: vi.fn(),
}));

vi.mock("../lib/projects-client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/projects-client")>();
  return {
    ...actual,
    listGitHubRepos: projectsClientMocks.listGitHubRepos,
    inspectGitHubRepo: projectsClientMocks.inspectGitHubRepo,
    checkSubdomainAvailability: projectsClientMocks.checkSubdomainAvailability,
    createGitProject: projectsClientMocks.createGitProject,
    triggerProjectDeploy: projectsClientMocks.triggerProjectDeploy,
    wakeProject: projectsClientMocks.wakeProject,
    getDeploymentDetail: projectsClientMocks.getDeploymentDetail,
    promoteDeployment: projectsClientMocks.promoteDeployment,
    subscribeDeploymentStream: projectsClientMocks.subscribeDeploymentStream,
    updateProjectDeploymentSettings: projectsClientMocks.updateProjectDeploymentSettings,
    getProject: projectsClientMocks.getProject,
  };
});

import DeploymentDetailView from "../components/DeploymentDetailView";
import GitHubRepoImportPanel from "../components/GitHubRepoImportPanel";
import NewDeployConfigurator, {
  parseDotEnvBlock,
} from "../components/NewDeployConfigurator";
import type {
  AuthUserResponse,
  DeploymentDetailResponse,
  GitHubInspectResponse,
} from "../components/types";

const GH_USER: AuthUserResponse = {
  authenticated: true,
  user_id: "usr-gh-1",
  username: "devuser",
  role: "user",
  scopes: ["sessions", "terminal"],
  auth_provider: "github",
  csrf_token: "csrf-1",
};

describe("Vercel-style GitHub Auto-Import & Deploy Pipeline UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    projectsClientMocks.subscribeDeploymentStream.mockImplementation(() => () => {});
  });

  it("auto-loads GitHub repos, filters by search/owner, refreshes, and links Import -> /new", async () => {
    projectsClientMocks.listGitHubRepos.mockResolvedValue({
      items: [
        {
          id: 1,
          full_name: "devuser/next-storefront",
          owner: "devuser",
          name: "next-storefront",
          private: true,
          default_branch: "main",
          language: "TypeScript",
          pushed_at: new Date().toISOString(),
          html_url: "https://github.com/devuser/next-storefront",
          installation_id: 77,
          from_installation: true,
          permissions: { push: true },
        },
        {
          id: 2,
          full_name: "acme/ml-api",
          owner: "acme",
          name: "ml-api",
          private: false,
          default_branch: "develop",
          language: "Python",
          pushed_at: new Date().toISOString(),
          html_url: "https://github.com/acme/ml-api",
          installation_id: null,
          from_installation: false,
          permissions: { pull: true },
        },
      ],
      owners: ["devuser", "acme"],
      total: 2,
      cached: false,
      install_url: "https://github.com/apps/branchbox/installations/new",
    });

    render(<GitHubRepoImportPanel enabled={true} />);

    await waitFor(() => {
      expect(screen.getByText("devuser/next-storefront")).toBeTruthy();
      expect(screen.getByText("acme/ml-api")).toBeTruthy();
    });

    const manageLink = screen.getByRole("link", {
      name: /manage github repo access/i,
    });
    expect(manageLink.getAttribute("href")).toBe(
      "https://github.com/apps/branchbox/installations/new"
    );

    const importLinks = screen.getAllByRole("link", { name: /import/i });
    expect(importLinks[0].getAttribute("href")).toBe(
      "/new?repo=devuser%2Fnext-storefront&branch=main"
    );

    // Search filters client list immediately
    fireEvent.change(screen.getByLabelText("Search GitHub repositories"), {
      target: { value: "ml-api" },
    });
    expect(screen.queryByText("devuser/next-storefront")).toBeNull();
    expect(screen.getByText("acme/ml-api")).toBeTruthy();

    // Refresh forces refresh=true backend query
    fireEvent.click(screen.getByLabelText("Refresh GitHub repositories"));
    await waitFor(() => {
      expect(projectsClientMocks.listGitHubRepos).toHaveBeenCalledWith({
        refresh: true,
      });
    });
  });

  it("inspects repo on /new, parses pasted .env block, checks subdomain, and launches async deploy", async () => {
    const inspectMock: GitHubInspectResponse = {
      full_name: "devuser/mono-store",
      owner: "devuser",
      name: "mono-store",
      private: true,
      html_url: "https://github.com/devuser/mono-store",
      clone_url: "https://github.com/devuser/mono-store.git",
      default_branch: "main",
      branch: "main",
      branches: ["main", "staging"],
      root_dir: "apps/web",
      candidate_roots: [
        { path: ".", label: "Repository Root (.)", framework: null },
        { path: "apps/web", label: "apps/web", framework: "nextjs" },
      ],
      framework: "nextjs",
      package_manager: "pnpm",
      install_cmd: "pnpm install --frozen-lockfile",
      build_cmd: "pnpm run build",
      start_cmd: "pnpm start",
      output_dir: ".next",
      suggested_subdomain: "mono-store-web",
      env_example_keys: [
        {
          key: "DATABASE_URL",
          required: true,
          is_secret: true,
          source: ".env.example",
        },
      ],
      has_prisma: true,
      has_dockerfile: false,
    };

    projectsClientMocks.inspectGitHubRepo.mockResolvedValue(inspectMock);
    projectsClientMocks.checkSubdomainAvailability.mockResolvedValue({
      subdomain: "mono-store-web",
      available: true,
      domain: "mono-store-web.branchbox.tech",
      reason: null,
    });
    projectsClientMocks.createGitProject.mockResolvedValue({
      id: "proj-new-1",
      name: "mono-store-web",
      slug: "mono-store-web",
      source_type: "git",
      default_branch: "main",
      workspace_volume_name: "branchbox-ws-1",
      workspace_status: "stopped",
      last_active_at: new Date().toISOString(),
      created_at: new Date().toISOString(),
    });
    projectsClientMocks.triggerProjectDeploy.mockResolvedValue({
      id: "dep-1",
      project_id: "proj-new-1",
      subdomain: "mono-store-web",
      domain: "mono-store-web.branchbox.tech",
      url: "https://mono-store-web.branchbox.tech",
      image_ref: "branchbox-registry:5000/deploy-proj-new-1:v1",
      status: "building",
      scale_to_zero: true,
      idle_timeout_seconds: 900,
      memory_limit_mb: 512,
      cpu_limit: 1,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      releases: [
        {
          id: "rel-new-1",
          deployment_id: "dep-1",
          project_id: "proj-new-1",
          version: 1,
          image_ref: "branchbox-registry:5000/deploy-proj-new-1:v1",
          status: "building",
          created_at: new Date().toISOString(),
        },
      ],
    });

    expect(
      parseDotEnvBlock('DATABASE_URL="postgres://u:p@h/db"\n# comment\nexport API_KEY=sec_99')
    ).toEqual([
      { key: "DATABASE_URL", value: "postgres://u:p@h/db" },
      { key: "API_KEY", value: "sec_99" },
    ]);

    const onNavigate = vi.fn();
    render(
      <NewDeployConfigurator
        user={GH_USER}
        onLogout={vi.fn()}
        initialRepo="devuser/mono-store"
        initialBranch="main"
        onNavigate={onNavigate}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("Prisma detected")).toBeTruthy();
      expect(screen.getAllByDisplayValue("mono-store-web").length).toBeGreaterThanOrEqual(1);
    });

    await waitFor(() => {
      expect(
        screen.getByText("mono-store-web.branchbox.tech is available")
      ).toBeTruthy();
    });

    // Bulk paste .env block
    fireEvent.click(screen.getByRole("button", { name: /paste \.env/i }));
    fireEvent.change(screen.getByLabelText(/paste \.env contents/i), {
      target: {
        value: 'DATABASE_URL="postgresql://db/prod"\nSTRIPE_KEY=sk_live_123',
      },
    });
    fireEvent.click(
      screen.getByRole("button", { name: /parse & add variables/i })
    );

    fireEvent.click(screen.getByRole("button", { name: /save & deploy/i }));

    await waitFor(() => {
      expect(projectsClientMocks.createGitProject).toHaveBeenCalledWith(
        expect.objectContaining({
          repoUrl: "https://github.com/devuser/mono-store",
          autoStart: false,
          deployImmediately: false,
          secrets: {
            DATABASE_URL: "postgresql://db/prod",
            STRIPE_KEY: "sk_live_123",
          },
        })
      );
      expect(projectsClientMocks.triggerProjectDeploy).toHaveBeenCalledWith(
        "proj-new-1",
        expect.objectContaining({
          subdomain: "mono-store-web",
          root_dir: "apps/web",
          auto_deploy: false,
          async_mode: true,
        })
      );
      expect(onNavigate).toHaveBeenCalledWith(
        "/projects/proj-new-1/deployments/rel-new-1"
      );
    });
  });

  it("renders failed deployment recovery controls and promotes a prior release cleanly", async () => {
    const failedDetail: DeploymentDetailResponse = {
      deployment: {
        id: "dep-1",
        project_id: "proj-1",
        subdomain: "myapp",
        domain: "myapp.branchbox.tech",
        url: "https://myapp.branchbox.tech",
        image_ref: "branchbox-registry:5000/deploy-proj-1:v1",
        status: "failed",
        active_release_id: null,
        scale_to_zero: true,
        idle_timeout_seconds: 900,
        memory_limit_mb: 512,
        cpu_limit: 1,
        auto_deploy: true,
        branch: "main",
        root_dir: ".",
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        releases: [
          {
            id: "rel-2",
            deployment_id: "dep-1",
            project_id: "proj-1",
            version: 2,
            image_ref: "branchbox-registry:5000/deploy-proj-1:v2",
            status: "failed",
            build_stage: "building",
            error: "Missing DATABASE_URL during prisma generate",
            diagnostic: {
              error_code: "build_failed",
              failing_stage: "build",
              category: "user_actionable",
              summary: "Prisma build missing env var",
              suggested_action: "Add DATABASE_URL under Environment Variables",
              retryable_with_overrides: true,
              log_tail: [],
            },
            created_at: new Date().toISOString(),
          },
          {
            id: "rel-1",
            deployment_id: "dep-1",
            project_id: "proj-1",
            version: 1,
            image_ref: "branchbox-registry:5000/deploy-proj-1:v1",
            status: "superseded",
            build_stage: "live",
            created_at: new Date().toISOString(),
          },
        ],
      },
      release: {
        id: "rel-2",
        deployment_id: "dep-1",
        project_id: "proj-1",
        version: 2,
        image_ref: "branchbox-registry:5000/deploy-proj-1:v2",
        status: "failed",
        build_stage: "building",
        error: "Missing DATABASE_URL during prisma generate",
        diagnostic: {
          error_code: "build_failed",
          failing_stage: "build",
          category: "user_actionable",
          summary: "Prisma build missing env var",
          suggested_action: "Add DATABASE_URL under Environment Variables",
          retryable_with_overrides: true,
          log_tail: [],
        },
        created_at: new Date().toISOString(),
      },
      logs: ["Installing dependencies...", "error: DATABASE_URL missing"],
    };

    projectsClientMocks.getDeploymentDetail.mockResolvedValue(failedDetail);
    projectsClientMocks.promoteDeployment.mockResolvedValue({
      ...failedDetail.deployment,
      status: "live",
      active_release_id: "rel-1",
    });

    render(
      <DeploymentDetailView
        user={GH_USER}
        onLogout={vi.fn()}
        projectId="proj-1"
        deployId="rel-2"
        initialDetail={failedDetail}
        initialProject={{
          id: "proj-1",
          name: "myapp",
          slug: "myapp",
          source_type: "git",
          default_branch: "main",
          workspace_volume_name: "branchbox-ws-1",
          workspace_status: "stopped",
          last_active_at: new Date().toISOString(),
          created_at: new Date().toISOString(),
        }}
      />
    );

    expect(
      screen.getByText(/missing database_url during prisma generate/i)
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: /retry/i })).toBeTruthy();
    expect(
      screen.getByRole("button", { name: /edit env vars/i })
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: /edit build overrides/i })
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /promote/i }));
    await waitFor(() => {
      expect(projectsClientMocks.promoteDeployment).toHaveBeenCalledWith(
        "rel-1"
      );
    });
  });

  it("renders Sprint 2 service types, SQLite /data volume, preflight warnings, and strip_amd64_platform", async () => {
    const sprint2Inspect: GitHubInspectResponse = {
      full_name: "devuser/sqlite-bot",
      owner: "devuser",
      name: "sqlite-bot",
      private: false,
      html_url: "https://github.com/devuser/sqlite-bot",
      clone_url: "https://github.com/devuser/sqlite-bot.git",
      default_branch: "main",
      branch: "main",
      branches: ["main"],
      root_dir: ".",
      candidate_roots: [{ path: ".", label: "Repository Root (.)", framework: "nextjs" }],
      framework: "nextjs",
      service_type: "static",
      package_manager: "npm",
      install_cmd: "npm ci",
      build_cmd: "npm run build",
      start_cmd: "",
      output_dir: "out",
      suggested_subdomain: "sqlite-bot",
      env_example_keys: [],
      missing_env_vars: [
        {
          key: "OPENAI_API_KEY",
          required: true,
          is_secret: true,
          source: "code scan (src/App.tsx)",
        },
      ],
      preflight_warnings: [
        {
          kind: "localhost_url",
          severity: "warning",
          file: "src/App.tsx",
          line: 4,
          snippet: "fetch('http://localhost:8000/api')",
          message: "Hardcoded localhost URL in src/App.tsx:4",
        },
        {
          kind: "arm64_platform",
          severity: "warning",
          file: "Dockerfile",
          line: 1,
          message: "Dockerfile pins --platform=linux/amd64",
        },
      ],
      uses_sqlite: true,
      has_amd64_platform: true,
      has_prisma: false,
      has_dockerfile: true,
    };

    projectsClientMocks.inspectGitHubRepo.mockResolvedValue(sprint2Inspect);
    projectsClientMocks.checkSubdomainAvailability.mockResolvedValue({
      subdomain: "sqlite-bot",
      available: true,
      domain: "sqlite-bot.branchbox.tech",
      reason: null,
    });
    projectsClientMocks.createGitProject.mockResolvedValue({
      id: "proj-s2",
      name: "sqlite-bot",
      slug: "sqlite-bot",
      source_type: "git",
      default_branch: "main",
      workspace_volume_name: "branchbox-ws-s2",
      workspace_status: "stopped",
      last_active_at: new Date().toISOString(),
      created_at: new Date().toISOString(),
    });
    projectsClientMocks.triggerProjectDeploy.mockResolvedValue({
      id: "dep-s2",
      project_id: "proj-s2",
      subdomain: "sqlite-bot",
      domain: "sqlite-bot.branchbox.tech",
      url: "https://sqlite-bot.branchbox.tech",
      image_ref: "branchbox-registry:5000/deploy-proj-s2:v1",
      service_type: "web",
      status: "building",
      scale_to_zero: true,
      idle_timeout_seconds: 900,
      memory_limit_mb: 512,
      cpu_limit: 1,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      releases: [
        {
          id: "rel-s2",
          deployment_id: "dep-s2",
          project_id: "proj-s2",
          version: 1,
          image_ref: "branchbox-registry:5000/deploy-proj-s2:v1",
          status: "building",
          created_at: new Date().toISOString(),
        },
      ],
    });

    render(
      <NewDeployConfigurator
        user={GH_USER}
        onLogout={vi.fn()}
        initialRepo="devuser/sqlite-bot"
        initialBranch="main"
        onNavigate={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("SQLite detected")).toBeTruthy();
      expect(screen.getByText("Preflight Scanner")).toBeTruthy();
      expect(screen.getByText("src/App.tsx:4")).toBeTruthy();
      expect(screen.getByRole("button", { name: /Static Site/i }).getAttribute("aria-pressed")).toBe("true");
    });

    // Switch to Web Service + node20 runtime with Start Command -> exposes Persistent /data volume
    fireEvent.click(screen.getByRole("button", { name: /Web Service/i }));
    fireEvent.change(screen.getByLabelText(/Runtime/i), { target: { value: "node20" } });
    fireEvent.change(screen.getByLabelText(/Start Command/i), { target: { value: "npm start" } });
    const dataVolCheckbox = screen.getByLabelText(/Persistent \/data volume/i) as HTMLInputElement;
    expect(dataVolCheckbox.checked).toBe(true);

    // Fill detected missing env var and check strip --platform=linux/amd64
    fireEvent.change(screen.getByLabelText("Value for OPENAI_API_KEY"), {
      target: { value: "sk-test-val" },
    });
    const stripCheckbox = screen.getByLabelText(/Strip --platform=linux\/amd64/i) as HTMLInputElement;
    fireEvent.click(stripCheckbox);

    fireEvent.click(screen.getByRole("button", { name: /save & deploy/i }));

    await waitFor(() => {
      expect(projectsClientMocks.triggerProjectDeploy).toHaveBeenCalledWith(
        "proj-s2",
        expect.objectContaining({
          service_type: "web",
          enable_data_volume: true,
          strip_amd64_platform: true,
          scale_to_zero: true,
        })
      );
    });
  });

  it("renders background worker deployment details cleanly without a broken Visit Site link", () => {
    const workerDetail: DeploymentDetailResponse = {
      deployment: {
        id: "dep-wrk",
        project_id: "proj-wrk",
        subdomain: "discord-bot",
        domain: "discord-bot.branchbox.tech",
        url: "",
        image_ref: "branchbox-registry:5000/deploy-proj-wrk:v1",
        service_type: "worker",
        status: "live",
        active_release_id: "rel-wrk-1",
        scale_to_zero: false,
        idle_timeout_seconds: 900,
        memory_limit_mb: 512,
        cpu_limit: 1,
        auto_deploy: true,
        branch: "main",
        root_dir: ".",
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        releases: [
          {
            id: "rel-wrk-1",
            deployment_id: "dep-wrk",
            project_id: "proj-wrk",
            version: 1,
            image_ref: "branchbox-registry:5000/deploy-proj-wrk:v1",
            status: "live",
            build_stage: "live",
            created_at: new Date().toISOString(),
          },
        ],
      },
      release: {
        id: "rel-wrk-1",
        deployment_id: "dep-wrk",
        project_id: "proj-wrk",
        version: 1,
        image_ref: "branchbox-registry:5000/deploy-proj-wrk:v1",
        status: "live",
        build_stage: "live",
        created_at: new Date().toISOString(),
      },
      logs: ["Worker stable for 10s"],
    };

    render(
      <DeploymentDetailView
        user={GH_USER}
        onLogout={vi.fn()}
        projectId="proj-wrk"
        deployId="rel-wrk-1"
        initialDetail={workerDetail}
        initialProject={{
          id: "proj-wrk",
          name: "discord-bot",
          slug: "discord-bot",
          source_type: "git",
          default_branch: "main",
          workspace_volume_name: "branchbox-ws-wrk",
          workspace_status: "stopped",
          last_active_at: new Date().toISOString(),
          created_at: new Date().toISOString(),
        }}
      />
    );

    expect(screen.getByText("Background Worker")).toBeTruthy();
    expect(screen.getByText(/no public HTTP route/i)).toBeTruthy();
    expect(screen.queryByRole("link", { name: /visit site/i })).toBeNull();
  });

  it("renders Sprint 3 Managed Postgres/Redis, multi-service editor, and release command", async () => {
    const sprint3Inspect: GitHubInspectResponse = {
      full_name: "acme/fullstack-app",
      owner: "acme",
      name: "fullstack-app",
      private: false,
      html_url: "https://github.com/acme/fullstack-app",
      clone_url: "https://github.com/acme/fullstack-app.git",
      default_branch: "main",
      branch: "main",
      branches: ["main"],
      root_dir: ".",
      candidate_roots: [{ path: ".", label: "/ (root)" }],
      framework: "nextjs",
      service_type: "web",
      package_manager: "pnpm",
      install_cmd: "pnpm install",
      build_cmd: "pnpm build",
      start_cmd: "pnpm start",
      output_dir: ".next",
      suggested_subdomain: "fullstack-app",
      env_example_keys: [],
      missing_env_vars: [],
      preflight_warnings: [],
      uses_sqlite: false,
      has_amd64_platform: false,
      has_prisma: true,
      has_dockerfile: false,
      needs_postgres: true,
      needs_redis: true,
      detected_release_command: "npx prisma migrate deploy",
      compose_detected: true,
      services: [
        {
          name: "web",
          root_dir: "apps/web",
          service_type: "static",
          route_prefix: "/",
          framework: "vite",
          install_cmd: "pnpm install",
          build_cmd: "pnpm build",
          start_cmd: "",
          output_dir: "dist",
          detected_port: 8080,
        },
        {
          name: "api",
          root_dir: "apps/api",
          service_type: "web",
          route_prefix: "/api",
          framework: "fastapi",
          install_cmd: "pip install -r requirements.txt",
          build_cmd: "",
          start_cmd: "uvicorn main:app --host 0.0.0.0 --port 8000",
          output_dir: "",
          release_command: "alembic upgrade head",
          detected_port: 8000,
        },
        {
          name: "worker",
          root_dir: "apps/worker",
          service_type: "worker",
          route_prefix: null,
          framework: "python",
          install_cmd: "pip install -r requirements.txt",
          build_cmd: "",
          start_cmd: "python worker.py",
          output_dir: "",
        },
      ],
    };

    projectsClientMocks.checkSubdomainAvailability.mockResolvedValue({
      subdomain: "fullstack-app",
      available: true,
      domain: "fullstack-app.branchbox.tech",
    });
    projectsClientMocks.createGitProject.mockResolvedValue({
      id: "proj-s3",
      name: "fullstack-app",
      slug: "fullstack-app",
      source_type: "git",
      default_branch: "main",
      workspace_volume_name: "branchbox-ws-s3",
      workspace_status: "stopped",
      last_active_at: new Date().toISOString(),
      created_at: new Date().toISOString(),
    });
    projectsClientMocks.triggerProjectDeploy.mockResolvedValue({
      id: "dep-s3",
      project_id: "proj-s3",
      subdomain: "fullstack-app",
      domain: "fullstack-app.branchbox.tech",
      url: "https://fullstack-app.branchbox.tech",
      image_ref: "branchbox-registry:5000/deploy-proj-s3-api:v1",
      status: "building",
      scale_to_zero: true,
      idle_timeout_seconds: 900,
      memory_limit_mb: 512,
      cpu_limit: 1,
      managed_pg_enabled: true,
      managed_redis_enabled: true,
      release_command: "npx prisma migrate deploy",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      releases: [
        {
          id: "rel-s3-1",
          deployment_id: "dep-s3",
          project_id: "proj-s3",
          version: 1,
          image_ref: "branchbox-registry:5000/deploy-proj-s3-api:v1",
          status: "building",
          created_at: new Date().toISOString(),
        },
      ],
    });

    const onNavigate = vi.fn();
    render(
      <NewDeployConfigurator
        user={GH_USER}
        onLogout={vi.fn()}
        initialRepo="acme/fullstack-app"
        initialInspect={sprint3Inspect}
        onNavigate={onNavigate}
      />
    );

    expect(screen.getByText(/Multi-Service Architecture \(3 services\)/i)).toBeTruthy();
    expect(screen.getByText(/Compose detected/i)).toBeTruthy();
    expect(screen.getByText(/Attach Managed Postgres/i)).toBeTruthy();
    expect(screen.getByText(/Attach Managed Redis/i)).toBeTruthy();
    expect(
      (screen.getByLabelText(/Pre-Cutover Release Command/i) as HTMLInputElement).value
    ).toBe("npx prisma migrate deploy");

    fireEvent.click(screen.getByRole("button", { name: /save & deploy/i }));

    await waitFor(() => {
      expect(projectsClientMocks.createGitProject).toHaveBeenCalledWith(
        expect.objectContaining({
          attachManagedPg: true,
          attachManagedRedis: true,
          services: expect.arrayContaining([
            expect.objectContaining({ name: "web", route_prefix: "/" }),
            expect.objectContaining({ name: "api", route_prefix: "/api" }),
            expect.objectContaining({ name: "worker", service_type: "worker" }),
          ]),
        })
      );
      expect(projectsClientMocks.triggerProjectDeploy).toHaveBeenCalledWith(
        "proj-s3",
        expect.objectContaining({
          attach_managed_pg: true,
          attach_managed_redis: true,
          release_command: "npx prisma migrate deploy",
        })
      );
    });
  });

  it("renders Migrating & Verifying steps and cached multi-service cards in DeploymentDetailView", () => {
    const msDetail: DeploymentDetailResponse = {
      deployment: {
        id: "dep-ms",
        project_id: "proj-ms",
        subdomain: "fullstack",
        domain: "fullstack.branchbox.tech",
        url: "https://fullstack.branchbox.tech",
        image_ref: "branchbox-registry:5000/deploy-proj-ms-api:v2",
        service_type: "web",
        status: "live",
        active_release_id: "rel-ms-2",
        scale_to_zero: true,
        idle_timeout_seconds: 900,
        memory_limit_mb: 512,
        cpu_limit: 1,
        managed_pg_enabled: true,
        managed_redis_enabled: true,
        release_command: "alembic upgrade head",
        auto_deploy: true,
        branch: "main",
        root_dir: ".",
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        releases: [
          {
            id: "rel-ms-2",
            deployment_id: "dep-ms",
            project_id: "proj-ms",
            version: 2,
            image_ref: "branchbox-registry:5000/deploy-proj-ms-api:v2",
            status: "live",
            build_stage: "live",
            services: [
              {
                name: "web",
                service_type: "static",
                root_dir: "apps/web",
                route_prefix: "/",
                content_hash: "abc123",
                image_ref: "static-host://proj-ms__web/rel-ms-2",
                reused_cached: true,
                status: "live",
              },
              {
                name: "api",
                service_type: "web",
                root_dir: "apps/api",
                route_prefix: "/api",
                content_hash: "def456",
                image_ref: "branchbox-registry:5000/deploy-proj-ms-api:v2",
                port: 8000,
                reused_cached: false,
                status: "live",
              },
            ],
            created_at: new Date().toISOString(),
          },
        ],
      },
      release: {
        id: "rel-ms-2",
        deployment_id: "dep-ms",
        project_id: "proj-ms",
        version: 2,
        image_ref: "branchbox-registry:5000/deploy-proj-ms-api:v2",
        status: "live",
        build_stage: "live",
        services: [
          {
            name: "web",
            service_type: "static",
            root_dir: "apps/web",
            route_prefix: "/",
            content_hash: "abc123",
            image_ref: "static-host://proj-ms__web/rel-ms-2",
            reused_cached: true,
            status: "live",
          },
          {
            name: "api",
            service_type: "web",
            root_dir: "apps/api",
            route_prefix: "/api",
            content_hash: "def456",
            image_ref: "branchbox-registry:5000/deploy-proj-ms-api:v2",
            port: 8000,
            reused_cached: false,
            status: "live",
          },
        ],
        created_at: new Date().toISOString(),
      },
      logs: ["[migrate] Running alembic upgrade head", "[verify] fullstack.branchbox.tech/ -> HTTP 200"],
    };

    render(
      <DeploymentDetailView
        user={GH_USER}
        onLogout={vi.fn()}
        projectId="proj-ms"
        deployId="rel-ms-2"
        initialDetail={msDetail}
        initialProject={{
          id: "proj-ms",
          name: "fullstack",
          slug: "fullstack",
          source_type: "git",
          default_branch: "main",
          workspace_volume_name: "branchbox-ws-ms",
          workspace_status: "stopped",
          last_active_at: new Date().toISOString(),
          created_at: new Date().toISOString(),
        }}
      />
    );

    expect(screen.getByText("Migrating")).toBeTruthy();
    expect(screen.getByText("Verifying")).toBeTruthy();
    expect(screen.getByText("Managed Postgres")).toBeTruthy();
    expect(screen.getByText("Managed Redis")).toBeTruthy();
    expect(screen.getAllByText("Services (2)").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("Cached").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("/api").length).toBeGreaterThanOrEqual(1);
  });
});
