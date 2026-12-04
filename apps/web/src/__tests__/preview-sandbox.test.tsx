import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { BranchPreviewPane } from "../components/BranchPreviewPane";
import { SecurityGovernanceBar } from "../components/SecurityGovernanceBar";
import { BranchInstance } from "../components/types";

describe("Preview iframe sandbox & posture verification", () => {
  it("renders restrictive sandbox attributes without allow-top-navigation or allow-popups", () => {
    const instance: BranchInstance = {
      instance_id: "sess1-0",
      branch_name: "main",
      branch_slug: "main--app-sess1",
      status: "running",
      container_id: null,
      terminal_available: true,
      network_name: "isolated",
      preview_url: "https://main--app-sess1.preview.branchbox.dev",
      secondary_urls: {},
      resource_profile: "standard",
      mode: "nixpacks",
      services: [],
    };

    render(
      <BranchPreviewPane
        instance={instance}
        isDraggingDivider={false}
        onRestartBranch={vi.fn(async () => {})}
        onOpenTerminal={vi.fn()}
      />
    );

    const iframe = screen.getByTitle("Preview for main");
    expect(iframe).toHaveAttribute("sandbox", "allow-scripts allow-same-origin allow-forms");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-top-navigation");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-popups");
    expect(iframe).toHaveAttribute("referrerpolicy", "no-referrer");

    const termBtn = screen.getByTitle("Open interactive Linux terminal for this branch");
    expect(termBtn).not.toBeDisabled();
  });

  it("renders real security posture flags instead of static greenwash when pending", () => {
    render(
      <SecurityGovernanceBar
        sessionStatus="initializing"
        expiresAt={new Date(Date.now() + 600_000).toISOString()}
        posture={null}
        onExtendSession={vi.fn(async () => {})}
      />
    );
    expect(screen.getByText("Runtime: pending")).toBeInTheDocument();
    expect(screen.getByText("Isolation telemetry pending")).toBeInTheDocument();
  });
});
