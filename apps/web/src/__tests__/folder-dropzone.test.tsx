import "@testing-library/jest-dom/vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BranchPreviewPane } from "../components/BranchPreviewPane";
import { PreviewToolbar } from "../components/PreviewToolbar";
import { RepoForm } from "../components/RepoForm";
import { WorkspaceTopBar } from "../components/WorkspaceTopBar";
import { BranchInstance, SandboxSession } from "../components/types";
import { setCsrfToken } from "../lib/auth-client";

function makeWebkitFile(relPath: string, content: string): File {
  const name = relPath.split("/").pop() ?? "file.txt";
  const file = new File([content], name);
  Object.defineProperty(file, "webkitRelativePath", {
    value: relPath,
    configurable: true,
  });
  return file;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  setCsrfToken("");
});

describe("Phase 4 FolderDropzone & upload workspace UI integration", () => {
  it("renders dropzone below Git URL input and submits POST /api/sessions/upload with overrides", async () => {
    setCsrfToken("csrf-ui-test");
    const sentForms: FormData[] = [];

    class MockXHR {
      withCredentials = false;
      status = 201;
      responseText = JSON.stringify({
        session_id: "up-sess-ui-1",
        source_type: "upload",
        project_name: "local-next-app",
        upload_file_count: 2,
        upload_size_bytes: 512,
        repo_url: "upload://local/local-next-app",
        owner: "local",
        repo_name: "local-next-app",
        base_branch: "local",
        preview_url: "http://local--local-next-app-up-sess-ui-1.localtest.me",
        instances: [],
        status: "initializing",
        created_at: new Date().toISOString(),
        expires_at: new Date(Date.now() + 900_000).toISOString(),
        updated_at: new Date().toISOString(),
      });
      upload: { onprogress?: (ev: { lengthComputable: boolean; loaded: number; total: number }) => void } = {};
      onload?: () => void;
      onerror?: () => void;
      onabort?: () => void;

      open() {}
      setRequestHeader() {}
      abort() {}
      send(body: FormData) {
        sentForms.push(body);
        queueMicrotask(() => {
          this.upload.onprogress?.({ lengthComputable: true, loaded: 100, total: 100 });
          this.onload?.();
        });
      }
    }

    vi.stubGlobal("XMLHttpRequest", MockXHR);

    const onSessionCreated = vi.fn();
    render(<RepoForm onSessionCreated={onSessionCreated} />);

    // Primary Git URL bar stays front-and-center above the divider
    const gitInput = screen.getByLabelText("Git repository URL");
    const dividerText = screen.getByText("or run a local folder without Git");
    expect(gitInput).toBeInTheDocument();
    expect(dividerText).toBeInTheDocument();
    expect(
      Boolean(gitInput.compareDocumentPosition(dividerText) & Node.DOCUMENT_POSITION_FOLLOWING)
    ).toBe(true);

    // Choose folder containing skipped node_modules, .git, and .env secrets
    const folderInput = screen.getByLabelText("Choose local project folder");
    fireEvent.change(folderInput, {
      target: {
        files: [
          makeWebkitFile("my-app/package.json", '{"name":"my-app","scripts":{"dev":"next dev"}}'),
          makeWebkitFile("my-app/src/index.ts", "console.log('hello');"),
          makeWebkitFile("my-app/node_modules/pkg/index.js", "module.exports = {};"),
          makeWebkitFile("my-app/.git/HEAD", "ref: refs/heads/main"),
          makeWebkitFile("my-app/.env", "SECRET=do-not-upload"),
        ],
      },
    });

    await waitFor(() => expect(screen.getByLabelText("Local project name")).toHaveValue("my-app"));
    expect(screen.getByText(/2 files/i)).toBeInTheDocument();
    expect(screen.getByText(/skipped node_modules, \.git/i)).toBeInTheDocument();
    expect(
      screen.getByText("Skipped .env for safety — add secrets in Overrides")
    ).toBeInTheDocument();

    // Open Overrides and set Fast Preview + custom port before launching
    fireEvent.click(screen.getByText("Build & Env Overrides"));
    fireEvent.change(screen.getByLabelText("JS/TS Preview Mode"), {
      target: { value: "fast" },
    });
    fireEvent.change(screen.getAllByPlaceholderText("auto")[0], {
      target: { value: "4321" },
    });
    fireEvent.change(screen.getByLabelText("Local project name"), {
      target: { value: "Custom Local App" },
    });

    fireEvent.click(screen.getByRole("button", { name: /Launch Local Sandbox/i }));

    await waitFor(() =>
      expect(onSessionCreated).toHaveBeenCalledWith(
        expect.objectContaining({
          session_id: "up-sess-ui-1",
          source_type: "upload",
        })
      )
    );

    expect(sentForms).toHaveLength(1);
    expect(sentForms[0].get("project_name")).toBe("Custom Local App");
    const submittedOverrides = JSON.parse(String(sentForms[0].get("overrides_json")));
    expect(submittedOverrides).toMatchObject({
      preview_mode: "fast",
      port: 4321,
    });
  });

  it("supports direct .zip selection and clearing back to dropzone", async () => {
    render(<RepoForm onSessionCreated={vi.fn()} />);

    const zipInput = screen.getByLabelText("Choose local zip archive");
    const fakeZip = new File([new Uint8Array([0x50, 0x4b, 0x03, 0x04, 1, 2])], "my-demo.zip", {
      type: "application/zip",
    });

    fireEvent.change(zipInput, { target: { files: [fakeZip] } });

    await waitFor(() => expect(screen.getByLabelText("Local project name")).toHaveValue("my-demo"));
    expect(screen.getByText(/my-demo\.zip/i)).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("Clear selected local project"));
    expect(screen.getByText("Drop a local project folder or .zip archive")).toBeInTheDocument();
  });

  it("adapts workspace chrome cleanly for source_type='upload' and disables Git compare with tooltip", () => {
    const uploadInst: BranchInstance = {
      instance_id: "up1-0",
      branch_name: "local",
      branch_slug: "local--my-demo-up1",
      commit_sha: "abcdef123456",
      status: "building",
      network_name: "branchbox-iso-up1-0",
      preview_url: "http://local--my-demo-up1.localtest.me",
      secondary_urls: {},
      resource_profile: "standard",
      mode: "standard",
      services: [{ name: "web", state: "STARTING", port: 3000, is_primary_web: true }],
      source_type: "upload",
      project_name: "My Demo",
      upload_file_count: 18,
      upload_size_bytes: 20480,
    };

    const uploadSession: SandboxSession = {
      session_id: "up1",
      source_type: "upload",
      project_name: "My Demo",
      upload_file_count: 18,
      upload_size_bytes: 20480,
      repo_url: "upload://local/my-demo",
      owner: "local",
      repo_name: "my-demo",
      base_branch: "local",
      compare_branch: null,
      preview_url: uploadInst.preview_url,
      instances: [uploadInst],
      status: "initializing",
      created_at: new Date().toISOString(),
      expires_at: new Date(Date.now() + 900_000).toISOString(),
      max_expires_at: new Date(Date.now() + 3_500_000).toISOString(),
      updated_at: new Date().toISOString(),
    };

    render(
      <>
        <WorkspaceTopBar
          sessionId="up1"
          session={uploadSession}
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
        />
        <PreviewToolbar
          session={uploadSession}
          instances={[uploadInst]}
          viewport="full"
          onViewportChange={vi.fn()}
          onReloadBranch={vi.fn()}
          onRestartBranch={vi.fn(async () => {})}
          restartingByBranch={{}}
          onExtendSession={vi.fn(async () => {})}
        />
        <BranchPreviewPane instance={uploadInst} isDraggingDivider={false} />
      </>
    );

    expect(screen.getByText("My Demo")).toBeInTheDocument();
    expect(screen.getByText("local upload")).toBeInTheDocument();
    expect(screen.getByText("local")).toBeInTheDocument();
    expect(screen.getByText("18 files")).toBeInTheDocument();
    expect(screen.queryByLabelText("Open repository on GitHub")).not.toBeInTheDocument();
    expect(screen.queryByText("@abcdef1")).not.toBeInTheDocument();
    expect(screen.getByText("Upload Ready")).toBeInTheDocument();
    expect(screen.queryByText("Shallow Clone")).not.toBeInTheDocument();

    const compareButton = screen.getByRole("button", { name: /Compare/i });
    expect(compareButton).toBeDisabled();
    expect(compareButton).toHaveAttribute(
      "title",
      "Git branch comparison is available for repository sessions"
    );
  });

  it("shows Uploading -> Launching stage transitions and cancels cleanly mid-upload", async () => {
    setCsrfToken("csrf-cancel-ui");
    let emitProgress!: (loaded: number, total: number) => void;
    const xhrAbortSpy = vi.fn();

    class ControlledMockXHR {
      withCredentials = false;
      status = 201;
      responseText = "";
      upload: { onprogress?: (ev: { lengthComputable: boolean; loaded: number; total: number }) => void } = {};
      onload?: () => void;
      onerror?: () => void;
      onabort?: () => void;

      open() {}
      setRequestHeader() {}
      abort() {
        xhrAbortSpy();
        this.onabort?.();
      }
      send() {
        emitProgress = (loaded: number, total: number) => {
          this.upload.onprogress?.({ lengthComputable: true, loaded, total });
        };
      }
    }

    vi.stubGlobal("XMLHttpRequest", ControlledMockXHR);
    render(<RepoForm onSessionCreated={vi.fn()} />);

    const folderInput = screen.getByLabelText("Choose local project folder");
    fireEvent.change(folderInput, {
      target: {
        files: [makeWebkitFile("my-site/index.html", "<h1>hi</h1>")],
      },
    });

    await waitFor(() => expect(screen.getByLabelText("Local project name")).toHaveValue("my-site"));
    fireEvent.click(screen.getByRole("button", { name: /Launch Local Sandbox/i }));

    await waitFor(() => expect(typeof emitProgress).toBe("function"));
    act(() => {
      emitProgress(64, 100);
    });
    await waitFor(() => expect(screen.getByText("Uploading 64%...")).toBeInTheDocument());

    act(() => {
      emitProgress(100, 100);
    });
    await waitFor(() => expect(screen.getByText("Launching...")).toBeInTheDocument());

    // Cancel aborts XHR and restores interactive Launch Local Sandbox button immediately
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(xhrAbortSpy).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByText("Launch Local Sandbox")).toBeInTheDocument());
  });
});
