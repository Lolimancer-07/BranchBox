import fs from "node:fs";
import path from "node:path";
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { BrandLogo, BrandMark } from "../components/BrandLogo";
import { PreviewToolbar } from "../components/PreviewToolbar";
import { BranchPreviewPane } from "../components/BranchPreviewPane";
import {
  MultiBranchLogDrawer,
  resolveBottomDrawerDragState,
} from "../components/MultiBranchLogDrawer";
import { WorkspaceTopBar } from "../components/WorkspaceTopBar";
import { BranchInstance, SandboxSession } from "../components/types";

function buildInstance(overrides: Partial<BranchInstance> = {}): BranchInstance {
  return {
    instance_id: "sess1-0",
    branch_name: "main",
    branch_slug: "main--app-sess1",
    commit_sha: "b96026b1234567",
    status: "running",
    network_name: "branchbox-iso-sess1-0",
    preview_url: "http://main--app-sess1.localtest.me",
    secondary_urls: { api: "http://api--main--app-sess1.localtest.me" },
    resource_profile: "polyglot_ml",
    mode: "polyglot_supervisor",
    effective_config_source: "heuristic",
    backing_services: ["postgres", "redis"],
    backing_service_status: [
      { kind: "postgres", running: true, ready: true, detail: "ready" },
      { kind: "redis", running: true, ready: true, detail: "ready" },
    ],
    detected_stack: {
      mode: "polyglot_supervisor",
      resource_profile: "polyglot_ml",
      source: "heuristic",
      languages: ["Next.js", "Python ML"],
      has_mosquitto: false,
      has_c: false,
      has_python: true,
      has_ml: true,
      has_node: true,
      preview_mode: "fast",
      primary_web_port: 3000,
      services: [],
    },
    services: [
      { name: "web", state: "RUNNING", port: 3000, is_primary_web: true },
      { name: "api", state: "RUNNING", port: 8000, is_primary_web: false },
    ],
    security_posture: {
      runtime: "runsc",
      gvisor_enforced: true,
      network_internal: true,
      egress_blocked: true,
      read_only_rootfs: true,
      cap_drop_all: true,
      no_new_privileges: true,
      mem_limit: "3g",
      memswap_limit: "0",
      nano_cpus: 2_000_000_000,
      pids_limit: 512,
      nofile_limit: 2048,
    },
    timings: {
      clone_ms: 3100,
      build_ms: 4200,
      total_ms: 8500,
    },
    ...overrides,
  };
}

function buildSession(instances: BranchInstance[]): SandboxSession {
  return {
    session_id: "sess1",
    repo_url: "https://github.com/acme/uav-twin",
    owner: "acme",
    repo_name: "uav-twin",
    base_branch: instances[0]?.branch_name ?? "main",
    compare_branch: instances[1]?.branch_name ?? null,
    preview_url: instances[0]?.preview_url ?? "",
    instances,
    status: "running",
    created_at: new Date(Date.now() - 120_000).toISOString(),
    expires_at: new Date(Date.now() + 867_000).toISOString(),
    max_expires_at: new Date(Date.now() + 3_500_000).toISOString(),
    extended_count: 1,
    updated_at: new Date().toISOString(),
  };
}

describe("Workspace redesigned 2-bar chrome", () => {
  it("renders streamlined Row 1 & Row 2 without duplicate Terminal triggers and exposes New Repo / Exit Repo in overflow menu", async () => {
    const inst = buildInstance();
    const sess = buildSession([inst]);
    const onStop = vi.fn(async () => {});
    const onExit = vi.fn(async () => {});
    const onNewRepo = vi.fn();
    const onRelaunchRepo = vi.fn(async () => {});
    const onOpenRetryOverrides = vi.fn();
    const onManualRefresh = vi.fn(async () => {});
    const onExtend = vi.fn(async () => {});
    const onReload = vi.fn();
    const onRestart = vi.fn(async () => {});
    const onViewportChange = vi.fn();

    render(
      <>
        <WorkspaceTopBar
          sessionId="sess1"
          session={sess}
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
          onExtendSession={onExtend}
          onStopSession={onStop}
          onExitRepo={onExit}
          onOpenNewRepo={onNewRepo}
          onManualRefresh={onManualRefresh}
          onOpenRetryOverrides={onOpenRetryOverrides}
          onRelaunchRepo={onRelaunchRepo}
          isStopping={false}
          isExiting={false}
          isRefreshing={false}
          viewport="full"
          onViewportChange={onViewportChange}
        />
        <PreviewToolbar
          session={sess}
          instances={[inst]}
          viewport="full"
          onViewportChange={onViewportChange}
          onReloadBranch={onReload}
          onRestartBranch={onRestart}
          restartingByBranch={{}}
          onExtendSession={onExtend}
        />
      </>
    );

    // Logo acts as Home (no separate Home button); no standalone New Repo / Exit Repo / Terminal buttons in top bars
    expect(screen.getByTitle("Return to BranchBox Home")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Home$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^New Repo/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Exit Repo$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Terminal/i })).not.toBeInTheDocument();

    expect(screen.getByText("acme/uav-twin")).toBeInTheDocument();
    expect(screen.getByText("main")).toBeInTheDocument();
    expect(screen.getByText("Live")).toBeInTheDocument();
    expect(screen.getByText("@b96026b")).toBeInTheDocument();
    expect(screen.getByText("main--app-sess1.localtest.me")).toBeInTheDocument();

    // TTL inline extend trigger
    fireEvent.click(screen.getByLabelText("Extend idle TTL by 15 minutes"));
    await waitFor(() => expect(onExtend).toHaveBeenCalledTimes(1));

    // Reload and Restart icon triggers
    fireEvent.click(screen.getByLabelText("Reload preview iframe"));
    expect(onReload).toHaveBeenCalledWith("main--app-sess1");
    fireEvent.click(screen.getByLabelText("Restart branch container"));
    await waitFor(() => expect(onRestart).toHaveBeenCalledWith("main--app-sess1"));

    // Overflow menu exposes Refresh Session, New Repo / Upload, Retry with Overrides, Relaunch Repo, and Exit Repo
    const menuTrigger = screen.getByLabelText("Session overflow menu");
    fireEvent.click(menuTrigger);
    expect(menuTrigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("menuitem", { name: "Refresh Session" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "New Repo / Upload" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Retry with Overrides" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Relaunch Repo" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Exit Repo" })).toBeInTheDocument();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("menu", { name: "Session actions" })).not.toBeInTheDocument();

    fireEvent.click(menuTrigger);
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole("menu", { name: "Session actions" })).not.toBeInTheDocument();

    fireEvent.click(menuTrigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "New Repo / Upload" }));
    expect(onNewRepo).toHaveBeenCalledTimes(1);

    fireEvent.click(menuTrigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "Relaunch Repo" }));
    await waitFor(() => expect(onRelaunchRepo).toHaveBeenCalledTimes(1));

    fireEvent.click(menuTrigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "Exit Repo" }));
    await waitFor(() => expect(onExit).toHaveBeenCalledTimes(1));
  });

  it("opens and dismisses StackRuntimePopover cleanly with full telemetry sections, auto-heals, and TTL extend", async () => {
    const onExtend = vi.fn(async () => {});
    const inst = buildInstance({
      auto_heals: ["Bypassed Next.js TypeScript check in fast-preview"],
    });
    const sess = buildSession([inst]);

    const { rerender } = render(
      <PreviewToolbar
        session={sess}
        instances={[inst]}
        viewport="full"
        onViewportChange={vi.fn()}
        onReloadBranch={vi.fn()}
        onRestartBranch={vi.fn(async () => {})}
        restartingByBranch={{}}
        onExtendSession={onExtend}
      />
    );

    // No redundant Auto-healed badge outside popover in Row 2
    expect(screen.queryByRole("button", { name: /^Auto-healed$/i })).not.toBeInTheDocument();

    const trigger = screen.getByTitle("Inspect Stack, Isolation & Timings");
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");

    expect(await screen.findByText("gVisor (runsc)")).toBeInTheDocument();
    expect(screen.getByText(/Network isolated · Read-only root/)).toBeInTheDocument();
    expect(screen.getByText("3 GB · 2.0 vCPU")).toBeInTheDocument();
    expect(screen.getByText("fast-preview")).toBeInTheDocument();
    expect(screen.getByText("cfg:heuristic")).toBeInTheDocument();
    expect(screen.getByText("postgres")).toBeInTheDocument();
    expect(screen.getByText("redis")).toBeInTheDocument();
    expect(screen.getByText("Auto-heal applied")).toBeInTheDocument();
    expect(
      screen.getByText("Bypassed Next.js TypeScript check in fast-preview")
    ).toBeInTheDocument();
    expect(screen.getByText(/clone 3\.1s · build 4\.2s · total 8\.5s/)).toBeInTheDocument();

    const popoverExtend = screen.getByRole("button", { name: "+15m" });
    fireEvent.click(popoverExtend);
    await waitFor(() => expect(onExtend).toHaveBeenCalledTimes(1));

    // Escape closes popover
    fireEvent.keyDown(window, { key: "Escape" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("gVisor (runsc)")).not.toBeInTheDocument();

    // Outside mousedown also closes popover
    fireEvent.click(trigger);
    expect(screen.getByText("gVisor (runsc)")).toBeInTheDocument();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByText("gVisor (runsc)")).not.toBeInTheDocument();

    // Fallback Inspect runtime summary when stack languages/services are empty
    const bareInst = buildInstance({
      detected_stack: null,
      services: [],
    });
    rerender(
      <PreviewToolbar
        session={buildSession([bareInst])}
        instances={[bareInst]}
        viewport="full"
        onViewportChange={vi.fn()}
        onReloadBranch={vi.fn()}
        onRestartBranch={vi.fn(async () => {})}
        restartingByBranch={{}}
        onExtendSession={onExtend}
      />
    );
    expect(screen.getByText("Inspect runtime")).toBeInTheDocument();
  });

  it("renders dual pane sub-headers and Row 1 synced viewport switcher in Compare Mode", () => {
    const base = buildInstance();
    const compare = buildInstance({
      instance_id: "sess1-1",
      branch_name: "feature-x",
      branch_slug: "feature-x--app-sess1",
      commit_sha: "c0ffee1234567",
      preview_url: "http://feature-x--app-sess1.localtest.me",
    });
    const sess = buildSession([base, compare]);
    const onViewportChange = vi.fn();

    render(
      <>
        <WorkspaceTopBar
          sessionId="sess1"
          session={sess}
          activeCompareRef="feature-x"
          isMultiBranch={true}
          showCompareTabs={true}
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
          onViewportChange={onViewportChange}
        />
        <PreviewToolbar
          session={sess}
          instances={[base, compare]}
          viewport="full"
          onViewportChange={onViewportChange}
          onReloadBranch={vi.fn()}
          onRestartBranch={vi.fn(async () => {})}
          restartingByBranch={{}}
          onExtendSession={vi.fn(async () => {})}
          splitPercent={50}
          splitOrientation="horizontal"
        />
      </>
    );

    // Synced Viewport Switcher sits in Row 1 in Compare Mode (exactly one group)
    expect(screen.getAllByRole("group", { name: "Synced preview viewport width" })).toHaveLength(1);
    expect(screen.getByRole("status")).toHaveTextContent(/main\s*vs\s*feature-x/);
    expect(screen.getByText("@b96026b")).toBeInTheDocument();
    expect(screen.getByText("@c0ffee1")).toBeInTheDocument();
    expect(screen.getByText("main--app-sess1.localtest.me")).toBeInTheDocument();
    expect(screen.getByText("feature-x--app-sess1.localtest.me")).toBeInTheDocument();
    expect(screen.getByLabelText("Inspect main stack and runtime")).toBeInTheDocument();
    expect(screen.getByLabelText("Inspect feature-x stack and runtime")).toBeInTheDocument();
    expect(screen.getByLabelText("Reload feature-x preview")).toBeInTheDocument();
  });

  it("resizes bottom drawer to minimum, snaps minimized when dragged low, and toggles via active tab / Ctrl+J", () => {
    expect(
      resolveBottomDrawerDragState({
        clientY: 754,
        bottomY: 900,
        viewportHeight: 900,
        wasCollapsed: false,
      })
    ).toEqual({ collapsed: false, heightPx: 110 });

    expect(
      resolveBottomDrawerDragState({
        clientY: 810,
        bottomY: 900,
        viewportHeight: 900,
        wasCollapsed: false,
      })
    ).toEqual({ collapsed: true });

    expect(
      resolveBottomDrawerDragState({
        clientY: 760,
        bottomY: 900,
        viewportHeight: 900,
        wasCollapsed: true,
      })
    ).toEqual({ collapsed: false, heightPx: 110 });

    const { container } = render(
      <MultiBranchLogDrawer
        sessionId="sess1"
        branches={["main"]}
        serviceNames={["web"]}
        logs={[]}
        wsState="live"
        onClear={vi.fn()}
      />
    );

    const section = container.querySelector("section");
    expect(section).toHaveAttribute("data-collapsed", "false");

    const logsTab = screen.getByRole("tab", { name: /Build & Runtime Logs/i });
    expect(logsTab).toHaveAttribute("aria-selected", "true");

    // Clicking the currently active open tab minimizes the drawer (VS Code / Antigravity behavior)
    fireEvent.click(logsTab);
    expect(section).toHaveAttribute("data-collapsed", "true");
    expect(logsTab).toHaveAttribute("aria-selected", "false");
    expect(screen.getByLabelText("Expand bottom drawer")).toBeInTheDocument();

    // Clicking tab while minimized expands it back
    fireEvent.click(logsTab);
    expect(section).toHaveAttribute("data-collapsed", "false");
    expect(logsTab).toHaveAttribute("aria-selected", "true");

    // Dragging handle down to lowest position snaps drawer minimized
    Object.defineProperty(window, "innerHeight", { value: 900, configurable: true });
    const separator = screen.getByRole("separator", { name: "Resize bottom panel" });
    fireEvent.mouseDown(separator, { clientY: 600 });
    fireEvent.mouseMove(window, { clientY: 880 });
    fireEvent.mouseUp(window);
    expect(section).toHaveAttribute("data-collapsed", "true");

    // Ctrl+J toggles expand/collapse
    fireEvent.keyDown(window, { key: "j", ctrlKey: true });
    expect(section).toHaveAttribute("data-collapsed", "false");
  });

  it("shows exact health-probe blocker instead of GET / 200 runtime log during Isolated Net & Health", () => {
    const startingInst = buildInstance({
      status: "starting",
      services: [
        {
          name: "web",
          state: "RUNNING",
          port: 3000,
          port_open: true,
          http_ok: true,
          is_primary_web: true,
          detail: "ready",
        },
        {
          name: "api",
          state: "STARTING",
          port: 8000,
          port_open: false,
          http_ok: false,
          is_primary_web: false,
          detail: "HTTP 502",
        },
      ],
    });

    const { rerender } = render(
      <BranchPreviewPane
        instance={startingInst}
        isDraggingDivider={false}
        latestLog="GET / 200 in 24ms"
      />
    );

    expect(
      screen.getByText("web :3000 ready · waiting on api :8000 (502)")
    ).toBeInTheDocument();
    expect(screen.queryByText("GET / 200 in 24ms")).not.toBeInTheDocument();

    rerender(
      <BranchPreviewPane
        instance={buildInstance({
          status: "starting",
          services: [
            {
              name: "web",
              state: "RUNNING",
              port: 3000,
              port_open: true,
              http_ok: false,
              is_primary_web: true,
              detail: "waiting on Traefik router",
            },
          ],
        })}
        isDraggingDivider={false}
        latestLog="GET / 200 in 21ms"
      />
    );

    expect(screen.getByText("waiting on Traefik router")).toBeInTheDocument();
    expect(screen.queryByText("GET / 200 in 21ms")).not.toBeInTheDocument();
  });

  it("renders the Stitch Bracketed Branch logo mark and updated SVG favicon", () => {
    const { container, rerender } = render(<BrandLogo />);
    expect(screen.getByText("branchbox")).toHaveClass("tracking-[-0.03em]", "font-medium");

    const svg = container.querySelector("svg");
    expect(svg).toHaveAttribute("viewBox", "0 0 32 32");
    expect(svg).toHaveAttribute("width", "20");
    expect(svg).toHaveAttribute("height", "20");
    expect(container.querySelector('path[d="M9.5 5H4.5V27H9.5"]')).toHaveAttribute(
      "stroke",
      "#111827"
    );
    expect(container.querySelector('circle[cx="20.5"][cy="10.5"]')).toHaveAttribute(
      "fill",
      "#0891B2"
    );

    rerender(<BrandMark size={16} variant="dark" />);
    const compactSvg = container.querySelector("svg");
    expect(compactSvg).toHaveAttribute("width", "16");
    expect(container.querySelector('path[d="M9.5 5H4.5V27H9.5"]')).toHaveAttribute(
      "stroke",
      "#FFFFFF"
    );
    expect(container.querySelector('path[d="M9.5 5H4.5V27H9.5"]')).toHaveAttribute(
      "stroke-width",
      "3"
    );

    const iconSvg = fs.readFileSync(
      path.resolve(__dirname, "../app/icon.svg"),
      "utf-8"
    );
    expect(iconSvg).toContain('d="M9.5 5H4.5V27H9.5"');
    expect(iconSvg).toContain('fill="#0891B2"');
  });
});
