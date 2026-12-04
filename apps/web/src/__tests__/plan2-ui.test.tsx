import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { BranchPreviewPane } from "../components/BranchPreviewPane";
import {
  createEmptyOverridesDraft,
  serializeOverridesDraft,
} from "../components/OverridesEditor";
import { RepoForm } from "../components/RepoForm";
import { BranchInstance } from "../components/types";

describe("Plan 2 UI diagnostics, timings, overrides, and preflight", () => {
  it("renders C8 diagnostics card, S0 timing chips, C2 backing pills, and triggers Retry with Overrides", () => {
    const onRetry = vi.fn();
    const instance: BranchInstance = {
      instance_id: "sess1-0",
      branch_name: "main",
      branch_slug: "main--app-sess1",
      status: "failed",
      network_name: "isolated",
      preview_url: "http://main--app-sess1.localtest.me",
      secondary_urls: {},
      resource_profile: "standard",
      mode: "polyglot_supervisor",
      services: [],
      effective_config_source: "branchbox_yml",
      backing_services: ["postgres", "redis"],
      backing_service_status: [
        { kind: "postgres", running: true, ready: true, detail: "ready" },
        { kind: "redis", running: true, ready: true, detail: "ready" },
      ],
      timings: {
        clone_ms: 450,
        build_ms: 12400,
        total_ms: 14000,
        build_cache_hit: true,
        build_deduped: true,
      },
      error_code: "loopback_bind",
      error: "Bound to 127.0.0.1:8000",
      diagnostic: {
        error_code: "loopback_bind",
        failing_stage: "health_probe",
        category: "user_actionable",
        summary: "Process bound to loopback inside container.",
        suggested_action: "Enable loopback forwarder or bind 0.0.0.0:$PORT.",
        retryable_with_overrides: true,
        log_tail: ["[api] Uvicorn running on http://127.0.0.1:8000"],
      },
    };

    render(
      <BranchPreviewPane
        instance={instance}
        isDraggingDivider={false}
        onRestartBranch={vi.fn(async () => {})}
        onRetryWithOverrides={onRetry}
      />
    );

    expect(screen.getByText("cfg:branchbox_yml")).toBeInTheDocument();
    expect(screen.getByText("postgres")).toBeInTheDocument();
    expect(screen.getByText("redis")).toBeInTheDocument();
    expect(screen.getByText("cache-hit")).toBeInTheDocument();
    expect(screen.getByText("deduped")).toBeInTheDocument();
    expect(screen.getByText("build 12.4s")).toBeInTheDocument();
    expect(screen.getByText("loopback_bind")).toBeInTheDocument();
    expect(screen.getByText("stage: health_probe")).toBeInTheDocument();
    expect(screen.getByText(/Enable loopback forwarder/)).toBeInTheDocument();
    expect(screen.getByText("Copy Diagnostics")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Retry with Overrides"));
    expect(onRetry).toHaveBeenCalledWith(instance);
  });

  it("serializes valid SessionOverrides cleanly and rejects invalid ports", () => {
    const clean = createEmptyOverridesDraft({
      root_subdir: "apps/api",
      port: 8080,
      backing_services: ["postgres", "redis"],
      allow_submodules: true,
    });
    const ok = serializeOverridesDraft(clean);
    expect(ok.error).toBeNull();
    expect(ok.overrides).toMatchObject({
      root_subdir: "apps/api",
      port: 8080,
      backing_services: ["postgres", "redis"],
      allow_submodules: true,
    });

    const bad = { ...clean, port: "99999" };
    const invalid = serializeOverridesDraft(bad);
    expect(invalid.overrides).toBeNull();
    expect(invalid.error).toMatch(/1 and 65535/);
  });

  it("renders RepoForm Private Token and Advanced Overrides toggles", () => {
    render(<RepoForm onSessionCreated={vi.fn()} />);

    fireEvent.click(screen.getByText("Private Token"));
    expect(
      screen.getByLabelText("In-Memory Git Token (GitHub / GitLab / Bitbucket / Gitea)")
    ).toBeInTheDocument();

    fireEvent.click(screen.getByText("Advanced Overrides"));
    expect(screen.getByPlaceholderText("e.g. apps/web")).toBeInTheDocument();
  });
});

