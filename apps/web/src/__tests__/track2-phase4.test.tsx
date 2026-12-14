import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const pushMock = vi.fn();
const replaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: pushMock,
    replace: replaceMock,
  }),
  useParams: () => ({ id: "sess-1" }),
  useSearchParams: () => new URLSearchParams(),
}));

const termInstances: Array<{
  open: ReturnType<typeof vi.fn>;
  write: ReturnType<typeof vi.fn>;
  writeln: ReturnType<typeof vi.fn>;
  clear: ReturnType<typeof vi.fn>;
  dispose: ReturnType<typeof vi.fn>;
  onData: ReturnType<typeof vi.fn>;
  hasSelection: ReturnType<typeof vi.fn>;
  getSelection: ReturnType<typeof vi.fn>;
  cols: number;
  rows: number;
  loadAddon: ReturnType<typeof vi.fn>;
}> = [];

vi.mock("@xterm/xterm", () => ({
  Terminal: class MockTerminal {
    cols = 80;
    rows = 24;
    open = vi.fn();
    write = vi.fn();
    writeln = vi.fn();
    clear = vi.fn();
    dispose = vi.fn();
    onData = vi.fn(() => ({ dispose: vi.fn() }));
    hasSelection = vi.fn(() => false);
    getSelection = vi.fn(() => "");
    loadAddon = vi.fn();
    constructor() {
      termInstances.push(this);
    }
  },
}));

vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class MockFitAddon {
    fit = vi.fn();
  },
}));

const fetchAuthMock = vi.hoisted(() => ({
  requestWsToken: vi.fn().mockResolvedValue("ws-tok-1"),
  apiFetch: vi.fn(),
}));

vi.mock("../lib/auth-client", () => ({
  apiFetch: fetchAuthMock.apiFetch,
  requestWsToken: fetchAuthMock.requestWsToken,
  ensureCsrfToken: vi.fn().mockResolvedValue("csrf-tok"),
  fetchAuthConfig: vi.fn(),
  fetchCurrentUser: vi.fn(),
  logoutSession: vi.fn(),
}));

const projectsClientMocks = vi.hoisted(() => ({
  listProjects: vi.fn(),
  getProject: vi.fn(),
  wakeProject: vi.fn(),
  sleepProject: vi.fn(),
  deleteProject: vi.fn(),
  listProjectSecrets: vi.fn(),
  upsertProjectSecrets: vi.fn(),
  deleteProjectSecret: vi.fn(),
  getProjectGitStatus: vi.fn(),
  createGitProject: vi.fn(),
}));

vi.mock("../lib/projects-client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/projects-client")>();
  return {
    ...actual,
    listProjects: projectsClientMocks.listProjects,
    getProject: projectsClientMocks.getProject,
    wakeProject: projectsClientMocks.wakeProject,
    sleepProject: projectsClientMocks.sleepProject,
    deleteProject: projectsClientMocks.deleteProject,
    listProjectSecrets: projectsClientMocks.listProjectSecrets,
    upsertProjectSecrets: projectsClientMocks.upsertProjectSecrets,
    deleteProjectSecret: projectsClientMocks.deleteProjectSecret,
    getProjectGitStatus: projectsClientMocks.getProjectGitStatus,
    createGitProject: projectsClientMocks.createGitProject,
  };
});

import AccountMenu from "../components/AccountMenu";
import { PreviewToolbar } from "../components/PreviewToolbar";
import ProjectsDashboard from "../components/ProjectsDashboard";
import { TerminalPane } from "../components/TerminalPane";
import { WorkspaceTopBar } from "../components/WorkspaceTopBar";
import type {
  AuthUserResponse,
  BranchInstance,
  GitStatusResponse,
  ProjectResponse,
  SandboxSession,
} from "../components/types";
import { useSessionWorkspace } from "../hooks/useSessionWorkspace";

const GITHUB_USER: AuthUserResponse = {
  authenticated: true,
  user_id: "github:42",
  role: "user",
  scopes: ["sessions:write"],
  csrf_token: "csrf-1",
  username: "octocat",
  display_name: "The Octocat",
  avatar_url: "https://avatars.githubusercontent.com/u/583231?v=4",
  email: "octocat@github.com",
  auth_provider: "github",
};

const GUEST_USER: AuthUserResponse = {
  authenticated: true,
  user_id: "guest:anon123",
  role: "user",
  scopes: ["sessions:write"],
  csrf_token: "csrf-guest",
  auth_provider: "guest",
};

const SAMPLE_PROJECTS: ProjectResponse[] = [
  {
    id: "proj-running",
    name: "uav-digital-twin",
    slug: "uav-digital-twin",
    source_type: "git",
    repo_url: "https://github.com/octocat/uav-digital-twin",
    default_branch: "main",
    workspace_volume_name: "branchbox-ws-proj-running",
    workspace_status: "running",
    active_session_id: "sess-run-1",
    workspace_disk_mb: 180,
    workspace_quota_mb: 2048,
    quota_warning: false,
    secret_count: 2,
    created_at: new Date().toISOString(),
    last_active_at: new Date().toISOString(),
  },
  {
    id: "proj-sleeping",
    name: "local-ml-demo",
    slug: "local-ml-demo",
    source_type: "upload",
    repo_url: null,
    default_branch: "local",
    workspace_volume_name: "branchbox-ws-proj-sleeping",
    workspace_status: "sleeping",
    active_session_id: null,
    workspace_disk_mb: 1650,
    workspace_quota_mb: 2048,
    quota_warning: true,
    secret_count: 1,
    created_at: new Date().toISOString(),
    last_active_at: new Date().toISOString(),
  },
];

function makeInstance(): BranchInstance {
  return {
    instance_id: "sess-1-0",
    branch_name: "main",
    branch_slug: "main",
    commit_sha: "b96026b1234",
    container_id: "cid-1",
    terminal_available: true,
    network_name: "branchbox-iso-sess-1-0",
    preview_url: "https://main--demo.preview.branchbox.rocks",
    secondary_urls: {},
    services: [
      {
        name: "web",
        port: 3000,
        state: "RUNNING",
      },
    ],
    mode: "standard",
    resource_profile: "standard",
    status: "running",
    detected_stack: {
      mode: "standard",
      resource_profile: "standard",
      source: "heuristic",
      languages: ["Next.js", "TypeScript"],
      has_mosquitto: false,
      has_c: false,
      has_python: false,
      has_ml: false,
      has_node: true,
      preview_mode: "fast",
      primary_web_port: 3000,
      services: [],
    },
    backing_services: [],
  };
}

function makeSession(): SandboxSession {
  const inst = makeInstance();
  return {
    session_id: "sess-1",
    repo_url: "https://github.com/octocat/uav-digital-twin",
    owner: "octocat",
    repo_name: "uav-digital-twin",
    base_branch: "main",
    preview_url: inst.preview_url,
    instances: [inst],
    status: "running",
    created_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 900_000).toISOString(),
    updated_at: new Date().toISOString(),
    source_type: "git",
  };
}

describe("Track 2 Phase 4 UI & Workspace Flows", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    termInstances.length = 0;

    if (typeof globalThis.ResizeObserver === "undefined") {
      globalThis.ResizeObserver = class MockResizeObserver {
        observe = vi.fn();
        disconnect = vi.fn();
        unobserve = vi.fn();
      } as unknown as typeof ResizeObserver;
    }

    globalThis.WebSocket = class MockWebSocket {
      static OPEN = 1;
      readyState = 1;
      onopen: (() => void) | null = null;
      onmessage: ((e: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      onclose: (() => void) | null = null;
      send = vi.fn();
      close = vi.fn();
      constructor() {
        setTimeout(() => {
          this.onopen?.();
        }, 0);
      }
    } as unknown as typeof WebSocket;
  });

  it("renders Sign in with GitHub for guest/logged-out users and dropdown menu for GitHub users", async () => {
    const { rerender } = render(
      <AccountMenu
        user={GUEST_USER}
        authConfig={{
          auth_required: false,
          public_access_enabled: true,
          allow_insecure_local: false,
          passcode_enabled: false,
          preview_domain: "preview.branchbox.rocks",
          github_oauth_enabled: true,
        }}
      />
    );

    const signInLink = screen.getByRole("link", { name: /sign in with github/i });
    expect(signInLink.getAttribute("href")).toContain("/api/auth/github/login");

    const onLogout = vi.fn().mockResolvedValue(undefined);
    rerender(<AccountMenu user={GITHUB_USER} onLogout={onLogout} />);

    expect(screen.getByText("@octocat")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /account menu for @octocat/i }));

    expect(screen.getByRole("menuitem", { name: /my projects/i })).toBeTruthy();
    const supportLink = screen.getByRole("menuitem", { name: /support/i });
    expect(supportLink.getAttribute("href")).toContain("mailto:sibani@branchbox.tech");
    const signOutBtn = screen.getByRole("menuitem", { name: /sign out/i });
    fireEvent.click(signOutBtn);

    await waitFor(() => {
      expect(onLogout).toHaveBeenCalledTimes(1);
    });
  });

  it("renders Running/Sleeping dashboard states, handles Wake/Sleep/Delete, and saves Env Secrets", async () => {
    projectsClientMocks.listProjects.mockResolvedValue(SAMPLE_PROJECTS);
    projectsClientMocks.sleepProject.mockResolvedValue({
      ...SAMPLE_PROJECTS[0],
      workspace_status: "sleeping",
      active_session_id: null,
    });
    projectsClientMocks.wakeProject.mockResolvedValue({
      ...SAMPLE_PROJECTS[1],
      workspace_status: "running",
      active_session_id: "sess-woke-2",
    });
    projectsClientMocks.listProjectSecrets.mockResolvedValue({
      project_id: "proj-running",
      items: [
        {
          id: "sec-1",
          key: "API_TOKEN",
          masked_value: "•••••89ab",
          updated_at: new Date().toISOString(),
        },
      ],
    });
    projectsClientMocks.upsertProjectSecrets.mockResolvedValue({
      project_id: "proj-running",
      items: [
        {
          id: "sec-1",
          key: "API_TOKEN",
          masked_value: "•••••89ab",
          updated_at: new Date().toISOString(),
        },
        {
          id: "sec-2",
          key: "MQTT_URL",
          masked_value: "•••••1883",
          updated_at: new Date().toISOString(),
        },
      ],
    });
    projectsClientMocks.deleteProject.mockResolvedValue({
      project_id: "proj-running",
      deleted: true,
    });

    const onNavigate = vi.fn();
    render(
      <ProjectsDashboard
        user={GITHUB_USER}
        authConfig={{
          auth_required: true,
          allow_insecure_local: false,
          passcode_enabled: false,
          preview_domain: "preview.branchbox.rocks",
          github_oauth_enabled: true,
        }}
        onLogout={vi.fn()}
        onNavigate={onNavigate}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("uav-digital-twin")).toBeTruthy();
    });
    expect(screen.getAllByText("branchbox")).toHaveLength(1);
    expect(screen.getByText("Running")).toBeTruthy();
    expect(screen.getByText("Sleeping")).toBeTruthy();
    expect(screen.getByText("local-ml-demo")).toBeTruthy();

    // Open Env Secrets modal on running project
    const secretButtons = screen.getAllByRole("button", { name: /env secrets/i });
    fireEvent.click(secretButtons[0]);

    await waitFor(() => {
      expect(screen.getByText("API_TOKEN")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Secret key"), {
      target: { value: "MQTT_URL" },
    });
    fireEvent.change(screen.getByLabelText("Secret value"), {
      target: { value: "mqtt://broker:1883" },
    });
    fireEvent.click(screen.getByRole("button", { name: /save secret/i }));

    await waitFor(() => {
      expect(projectsClientMocks.upsertProjectSecrets).toHaveBeenCalledWith(
        "proj-running",
        { MQTT_URL: "mqtt://broker:1883" }
      );
      expect(screen.getByText(/secrets updated/i)).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /close env secrets/i }));

    // Put running project to sleep
    fireEvent.click(screen.getByRole("button", { name: /^sleep$/i }));
    await waitFor(() => {
      expect(projectsClientMocks.sleepProject).toHaveBeenCalledWith("proj-running");
    });

    // Wake sleeping project and navigate
    const wakeButtons = screen.getAllByRole("button", { name: /^wake$/i });
    fireEvent.click(wakeButtons[wakeButtons.length - 1]);
    await waitFor(() => {
      expect(projectsClientMocks.wakeProject).toHaveBeenCalledWith("proj-sleeping");
      expect(onNavigate).toHaveBeenCalledWith("/session/sess-woke-2?project=proj-sleeping");
    });

    // Delete first project via inline confirmation
    fireEvent.click(screen.getByRole("button", { name: "Delete uav-digital-twin" }));
    fireEvent.click(screen.getByRole("button", { name: /confirm delete/i }));
    await waitFor(() => {
      expect(projectsClientMocks.deleteProject).toHaveBeenCalledWith("proj-running");
    });
  });

  it("renders Git status pill in PreviewToolbar and persistent actions in WorkspaceTopBar", () => {
    const sess = makeSession();
    const gitStatus: GitStatusResponse = {
      project_id: "proj-running",
      branch: "main",
      upstream: "origin/main",
      ahead: 1,
      behind: 0,
      dirty: true,
      modified_count: 2,
      untracked_count: 1,
      staged_count: 0,
      clean: false,
    };

    const { rerender } = render(
      <>
        <WorkspaceTopBar
          sessionId="sess-1"
          session={sess}
          activeCompareRef={null}
          isMultiBranch={false}
          showCompareTabs={false}
          viewMode="both"
          onViewModeChange={vi.fn()}
          unreadDivergences={0}
          compareOpen={false}
          onToggleCompare={vi.fn()}
          onLaunchSideBySide={vi.fn()}
          compareActionLoading={false}
          onExtendSession={vi.fn()}
          onStopSession={vi.fn()}
          onExitRepo={vi.fn()}
          onOpenNewRepo={vi.fn()}
          onManualRefresh={vi.fn()}
          isStopping={false}
          isExiting={false}
          isRefreshing={false}
          viewport="full"
          onViewportChange={vi.fn()}
          user={GITHUB_USER}
          onSaveAsPersistentProject={vi.fn()}
        />
        <PreviewToolbar
          session={sess}
          instances={sess.instances}
          viewport="full"
          onViewportChange={vi.fn()}
          onReloadBranch={vi.fn()}
          onRestartBranch={vi.fn()}
          restartingByBranch={{}}
          onExtendSession={vi.fn()}
          gitStatus={gitStatus}
          isPersistentProject={true}
        />
      </>
    );

    expect(screen.getByText("main · 3 modified")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /session overflow menu/i }));
    expect(
      screen.getByRole("menuitem", { name: /save as persistent project/i })
    ).toBeTruthy();

    rerender(
      <>
        <WorkspaceTopBar
          sessionId="sess-1"
          session={sess}
          activeCompareRef={null}
          isMultiBranch={false}
          showCompareTabs={false}
          viewMode="both"
          onViewModeChange={vi.fn()}
          unreadDivergences={0}
          compareOpen={false}
          onToggleCompare={vi.fn()}
          onLaunchSideBySide={vi.fn()}
          compareActionLoading={false}
          onExtendSession={vi.fn()}
          onStopSession={vi.fn()}
          onExitRepo={vi.fn()}
          onOpenNewRepo={vi.fn()}
          onManualRefresh={vi.fn()}
          isStopping={false}
          isExiting={false}
          isRefreshing={false}
          viewport="full"
          onViewportChange={vi.fn()}
          user={GITHUB_USER}
          project={SAMPLE_PROJECTS[0]}
          onOpenSecrets={vi.fn()}
          onSleepProject={vi.fn()}
        />
        <PreviewToolbar
          session={sess}
          instances={sess.instances}
          viewport="full"
          onViewportChange={vi.fn()}
          onReloadBranch={vi.fn()}
          onRestartBranch={vi.fn()}
          restartingByBranch={{}}
          onExtendSession={vi.fn()}
          gitStatus={{ ...gitStatus, dirty: false, modified_count: 0, untracked_count: 0, clean: true }}
          isPersistentProject={true}
        />
      </>
    );

    expect(screen.getByText("main · clean")).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: /env secrets/i })).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: /sleep workspace/i })).toBeTruthy();
  });

  it("wakes sleeping persistent project in useSessionWorkspace and loads git status when running", async () => {
    const runningSess = {
      ...makeSession(),
      session_id: "sess-woke-9",
      persistent_project_id: "proj-sleep-9",
    };

    fetchAuthMock.apiFetch.mockImplementation(async (path: string) => {
      if (path.startsWith("/api/sessions/sess-1") || path.startsWith("/api/sessions/sess-woke-9")) {
        return new Response(JSON.stringify(runningSess), { status: 200 });
      }
      return new Response(JSON.stringify({ items: [], deltas: [] }), { status: 200 });
    });

    projectsClientMocks.getProject.mockResolvedValue({
      ...SAMPLE_PROJECTS[1],
      id: "proj-sleep-9",
      workspace_status: "sleeping",
      active_session_id: null,
    });
    projectsClientMocks.wakeProject.mockResolvedValue({
      ...SAMPLE_PROJECTS[1],
      id: "proj-sleep-9",
      workspace_status: "running",
      active_session_id: "sess-woke-9",
    });
    projectsClientMocks.getProjectGitStatus.mockResolvedValue({
      project_id: "proj-sleep-9",
      branch: "main",
      upstream: "origin/main",
      ahead: 0,
      behind: 0,
      dirty: false,
      modified_count: 0,
      untracked_count: 0,
      staged_count: 0,
      clean: true,
    });

    const { result } = renderHook(() =>
      useSessionWorkspace("sess-1", { projectId: "proj-sleep-9" })
    );

    await waitFor(() => {
      expect(projectsClientMocks.wakeProject).toHaveBeenCalledWith("proj-sleep-9");
    });

    expect(replaceMock).toHaveBeenCalledWith("/session/sess-woke-9?project=proj-sleep-9");

    await waitFor(() => {
      expect(result.current.isWakingProject).toBe(false);
    });
  });

  it("preserves xterm Terminal instance across reconnects so tmux scrollback stays intact", async () => {
    render(
      <TerminalPane
        sessionId="sess-1"
        instanceId="sess-1-0"
        branchName="main"
        containerId="cid-1"
        terminalAvailable={true}
        status="running"
      />
    );

    await waitFor(() => {
      expect(termInstances.length).toBe(1);
    });

    const firstTerm = termInstances[0];
    expect(firstTerm.dispose).not.toHaveBeenCalled();

    // Click Restart Shell / Reconnect button
    fireEvent.click(screen.getByRole("button", { name: /restart shell/i }));

    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    // Terminal instance was reused without wiping/disposing scrollback
    expect(termInstances.length).toBe(1);
    expect(firstTerm.dispose).not.toHaveBeenCalled();
  });
});
