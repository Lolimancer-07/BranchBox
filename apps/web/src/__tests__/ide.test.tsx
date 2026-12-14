import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BranchInstance, SandboxSession } from "../components/types";
import { CodeDiffViewer } from "../components/CodeDiffViewer";
import { PreviewToolbar } from "../components/PreviewToolbar";
import { WorkspaceIdeWorkbench } from "../components/ide/WorkspaceIdeWorkbench";

const {
  loaderConfigMock,
  fetchTreeMock,
  fetchContentMock,
  saveContentMock,
  createEntryMock,
  renameEntryMock,
  deleteEntryMock,
  searchFilesMock,
  fetchDiffMock,
  apiFetchMock,
} = vi.hoisted(() => ({
  loaderConfigMock: vi.fn(),
  fetchTreeMock: vi.fn(),
  fetchContentMock: vi.fn(),
  saveContentMock: vi.fn(),
  createEntryMock: vi.fn(),
  renameEntryMock: vi.fn(),
  deleteEntryMock: vi.fn(),
  searchFilesMock: vi.fn(),
  fetchDiffMock: vi.fn(),
  apiFetchMock: vi.fn(),
}));

vi.mock("@monaco-editor/react", () => ({
  __esModule: true,
  loader: {
    config: loaderConfigMock,
    init: vi.fn(),
  },
  default: ({
    value,
    onChange,
    language,
    path,
    options,
  }: {
    value?: string;
    onChange?: (val: string) => void;
    language?: string;
    path?: string;
    options?: { readOnly?: boolean; wordWrap?: string };
  }) => (
    <textarea
      data-testid="monaco-code-editor"
      data-language={language}
      data-path={path}
      data-readonly={options?.readOnly ? "true" : "false"}
      data-wordwrap={options?.wordWrap}
      value={value ?? ""}
      readOnly={Boolean(options?.readOnly)}
      onChange={(e) => onChange?.(e.target.value)}
    />
  ),
  DiffEditor: ({
    original,
    modified,
    language,
  }: {
    original?: string;
    modified?: string;
    language?: string;
  }) => (
    <div
      data-testid="monaco-diff-editor"
      data-language={language}
      data-original={original ?? ""}
      data-modified={modified ?? ""}
    >
      <span>{`HEAD:${original ?? ""}`}</span>
      <span>{`WORK:${modified ?? ""}`}</span>
    </div>
  ),
}));

vi.mock("../lib/auth-client", () => ({
  apiFetch: (...args: unknown[]) => apiFetchMock(...args),
}));

vi.mock("../lib/workspace-files-client", async () => {
  const actual = await vi.importActual<typeof import("../lib/workspace-files-client")>(
    "../lib/workspace-files-client"
  );
  return {
    ...actual,
    fetchWorkspaceTree: (...args: unknown[]) => fetchTreeMock(...args),
    fetchWorkspaceFileContent: (...args: unknown[]) => fetchContentMock(...args),
    saveWorkspaceFileContent: (...args: unknown[]) => saveContentMock(...args),
    createWorkspaceEntry: (...args: unknown[]) => createEntryMock(...args),
    renameWorkspaceEntry: (...args: unknown[]) => renameEntryMock(...args),
    deleteWorkspaceEntry: (...args: unknown[]) => deleteEntryMock(...args),
    searchWorkspaceFiles: (...args: unknown[]) => searchFilesMock(...args),
    fetchWorkspaceFileDiff: (...args: unknown[]) => fetchDiffMock(...args),
  };
});

import { WorkspaceFileApiError } from "../lib/workspace-files-client";

function buildInstance(overrides: Partial<BranchInstance> = {}): BranchInstance {
  return {
    instance_id: "main--app-sess1",
    branch_name: "main",
    branch_slug: "main",
    commit_sha: "b96026b",
    status: "running",
    network_name: "branchbox-iso-main",
    preview_url: "http://main--app-sess1.localtest.me",
    secondary_urls: {},
    resource_profile: "standard",
    mode: "recipe",
    services: [],
    effective_config_source: "heuristic",
    ...overrides,
  };
}

function buildSession(instances: BranchInstance[]): SandboxSession {
  const now = new Date().toISOString();
  return {
    session_id: "app-sess1",
    repo_url: "https://github.com/acme/webapp",
    owner: "acme",
    repo_name: "webapp",
    base_branch: "main",
    preview_url: "http://main--app-sess1.localtest.me",
    created_at: now,
    updated_at: now,
    expires_at: new Date(Date.now() + 900_000).toISOString(),
    status: "running",
    instances,
  };
}

describe("IDE Phase 2 UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    fetchTreeMock.mockImplementation(async (_projectId: string, relPath = "") => {
      if (relPath === "src") {
        return {
          path: "src",
          entries: [
            {
              name: "index.ts",
              path: "src/index.ts",
              type: "file",
              size: 42,
              git_status: "M",
            },
          ],
        };
      }
      return {
        path: "",
        entries: [
          {
            name: "src",
            path: "src",
            type: "dir",
            has_children: true,
          },
          {
            name: "app.tsx",
            path: "app.tsx",
            type: "file",
            size: 120,
            git_status: "M",
          },
          {
            name: "README.md",
            path: "README.md",
            type: "file",
            size: 32,
          },
          {
            name: "logo.png",
            path: "logo.png",
            type: "file",
            size: 2048,
          },
        ],
      };
    });

    fetchContentMock.mockImplementation(async (_projectId: string, filePath: string) => {
      if (filePath === "logo.png") {
        return {
          path: "logo.png",
          content: "",
          size: 2048,
          mtime_ms: 500,
          is_binary: true,
          language_hint: "plaintext",
        };
      }
      if (filePath === "README.md") {
        return {
          path: "README.md",
          content: "# BranchBox\n",
          size: 12,
          mtime_ms: 800,
          is_binary: false,
          language_hint: "markdown",
        };
      }
      if (filePath === "src/index.ts") {
        return {
          path: "src/index.ts",
          content: "export const token = 'abc';\n",
          size: 28,
          mtime_ms: 900,
          is_binary: false,
          language_hint: "typescript",
        };
      }
      return {
        path: filePath,
        content: `export default function App() { return "${filePath}"; }\n`,
        size: 56,
        mtime_ms: 1000,
        is_binary: false,
        language_hint: "typescript",
      };
    });

    saveContentMock.mockImplementation(
      async (_projectId: string, payload: { path: string; content: string }) => ({
        path: payload.path,
        size: payload.content.length,
        mtime_ms: 2000,
        language_hint: "typescript",
      })
    );

    createEntryMock.mockResolvedValue({ path: "src/utils.ts", type: "file" });
    renameEntryMock.mockResolvedValue({ old_path: "app.tsx", new_path: "main.tsx" });
    deleteEntryMock.mockResolvedValue({ path: "README.md" });
    searchFilesMock.mockResolvedValue({
      query: "token",
      truncated: false,
      matches: [
        {
          path: "src/index.ts",
          line_number: 1,
          line_text: "export const token = 'abc';",
          match_type: "content",
        },
      ],
    });
    fetchDiffMock.mockResolvedValue({
      path: "app.tsx",
      has_changes: true,
      diff_text: "--- a/app.tsx\n+++ b/app.tsx",
      original_content: 'export default function App() { return "HEAD"; }\n',
      modified_content: 'export default function App() { return "app.tsx"; }\n',
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("renders Preview / Split / Code mode switcher only for persistent projects and calls onIdeModeChange", () => {
    const inst = buildInstance();
    const sess = buildSession([inst]);
    const onIdeModeChange = vi.fn();

    const { rerender } = render(
      <PreviewToolbar
        session={sess}
        instances={[inst]}
        viewport="full"
        onViewportChange={vi.fn()}
        onReloadBranch={vi.fn()}
        onRestartBranch={vi.fn(async () => {})}
        restartingByBranch={{}}
        onExtendSession={vi.fn(async () => {})}
        isPersistentProject={false}
        ideMode="preview"
        onIdeModeChange={onIdeModeChange}
      />
    );

    expect(screen.queryByRole("group", { name: "Workspace layout mode" })).not.toBeInTheDocument();

    rerender(
      <PreviewToolbar
        session={sess}
        instances={[inst]}
        viewport="full"
        onViewportChange={vi.fn()}
        onReloadBranch={vi.fn()}
        onRestartBranch={vi.fn(async () => {})}
        restartingByBranch={{}}
        onExtendSession={vi.fn(async () => {})}
        isPersistentProject={true}
        ideMode="preview"
        onIdeModeChange={onIdeModeChange}
      />
    );

    const group = screen.getByRole("group", { name: "Workspace layout mode" });
    expect(group).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview" })).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByRole("button", { name: "Split" }));
    expect(onIdeModeChange).toHaveBeenCalledWith("split");

    fireEvent.click(screen.getByRole("button", { name: "Code" }));
    expect(onIdeModeChange).toHaveBeenCalledWith("code");
  });

  it("configures Monaco to self-hosted /monaco/vs before CodeDiffViewer mounts", () => {
    render(
      <CodeDiffViewer
        sessionId="sess-1"
        baseBranch="main"
        compareBranch="feat"
        diffSummary={null}
        diffLoading={false}
        diffError={null}
        onRefreshDiff={vi.fn()}
      />
    );
    expect(loaderConfigMock).toHaveBeenCalledWith({ paths: { vs: "/monaco/vs" } });
  });

  it("supports multi-tab editing, dirty dot, Ctrl+S save, tab close, and 409 conflict recovery", async () => {
    const onFileSaved = vi.fn();
    render(<WorkspaceIdeWorkbench projectId="proj-1" workspaceStatus="running" onFileSaved={onFileSaved} />);

    await screen.findByText("app.tsx");

    // Open two tabs
    fireEvent.click(screen.getByTitle("app.tsx"));
    const editor = await screen.findByTestId("monaco-code-editor");
    expect(editor).toHaveValue('export default function App() { return "app.tsx"; }\n');

    fireEvent.click(screen.getByTitle("README.md"));
    await waitFor(() =>
      expect(screen.getByTestId("monaco-code-editor")).toHaveValue("# BranchBox\n")
    );

    // Switch back to app.tsx and edit buffer
    fireEvent.click(screen.getAllByTitle("app.tsx")[0]);
    fireEvent.change(await screen.findByTestId("monaco-code-editor"), {
      target: { value: "export const updated = true;\n" },
    });

    expect(screen.getByLabelText("Unsaved changes in app.tsx")).toHaveTextContent("●");

    // Close README.md tab via close button
    fireEvent.click(screen.getByLabelText("Close README.md"));
    expect(screen.queryByLabelText("Close README.md")).not.toBeInTheDocument();

    // Save via Ctrl+S
    fireEvent.keyDown(window, { key: "s", ctrlKey: true });
    await waitFor(() =>
      expect(saveContentMock).toHaveBeenCalledWith("proj-1", {
        path: "app.tsx",
        content: "export const updated = true;\n",
        expected_mtime_ms: 1000,
      })
    );
    await waitFor(() =>
      expect(screen.queryByLabelText("Unsaved changes in app.tsx")).not.toBeInTheDocument()
    );
    expect(onFileSaved).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Saved")).toBeInTheDocument();

    // Trigger 409 conflict on next save and resolve via Overwrite Disk
    saveContentMock.mockRejectedValueOnce(
      new WorkspaceFileApiError(409, "File changed externally on disk")
    );
    fireEvent.change(screen.getByTestId("monaco-code-editor"), {
      target: { value: "export const conflict = 1;\n" },
    });
    fireEvent.click(screen.getByLabelText("Save file"));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("changed externally on disk");

    saveContentMock.mockResolvedValueOnce({
      path: "app.tsx",
      size: 27,
      mtime_ms: 3000,
      language_hint: "typescript",
    });
    fireEvent.click(screen.getByRole("button", { name: "Overwrite Disk" }));

    await waitFor(() =>
      expect(saveContentMock).toHaveBeenLastCalledWith("proj-1", {
        path: "app.tsx",
        content: "export const conflict = 1;\n",
        expected_mtime_ms: undefined,
      })
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("supports lazy folder expansion, create/rename/delete, search (Ctrl+Shift+F), Quick Open (Ctrl+P), and HEAD diff", async () => {
    render(<WorkspaceIdeWorkbench projectId="proj-1" workspaceStatus="running" />);
    await screen.findByText("app.tsx");

    // Lazy folder expansion
    fireEvent.click(screen.getByTitle("src"));
    expect(await screen.findByTitle("src/index.ts")).toBeInTheDocument();
    expect(fetchTreeMock).toHaveBeenCalledWith("proj-1", "src", 2);

    // Create new file
    fireEvent.click(screen.getByLabelText("New file"));
    const createInput = screen.getByLabelText("New file path");
    fireEvent.change(createInput, { target: { value: "utils.ts" } });
    fireEvent.click(screen.getByLabelText("Create entry"));
    await waitFor(() =>
      expect(createEntryMock).toHaveBeenCalledWith("proj-1", {
        path: "src/utils.ts",
        type: "file",
        content: "",
      })
    );

    // Rename app.tsx -> main.tsx (updating open tab)
    fireEvent.click(screen.getByTitle("app.tsx"));
    await screen.findByTestId("monaco-code-editor");

    fireEvent.click(screen.getByLabelText("Rename app.tsx"));
    const renameInput = screen.getByLabelText("Rename app.tsx");
    fireEvent.change(renameInput, { target: { value: "main.tsx" } });
    fireEvent.click(screen.getByLabelText("Confirm rename"));
    await waitFor(() =>
      expect(renameEntryMock).toHaveBeenCalledWith("proj-1", {
        old_path: "app.tsx",
        new_path: "main.tsx",
      })
    );
    expect(screen.getByLabelText("Close main.tsx")).toBeInTheDocument();

    // Inline Diff toggle vs HEAD on active tab
    fireEvent.change(screen.getByTestId("monaco-code-editor"), {
      target: { value: 'export default function App() { return "edited"; }\n' },
    });
    fireEvent.click(screen.getByLabelText("Toggle Git diff"));
    const diffEditor = await screen.findByTestId("monaco-diff-editor");
    expect(fetchDiffMock).toHaveBeenCalledWith("proj-1", "main.tsx");
    expect(diffEditor).toHaveAttribute(
      "data-original",
      'export default function App() { return "HEAD"; }\n'
    );
    expect(diffEditor).toHaveAttribute(
      "data-modified",
      'export default function App() { return "edited"; }\n'
    );

    // Delete README.md
    fireEvent.click(screen.getByLabelText("Delete README.md"));
    fireEvent.click(screen.getByLabelText("Confirm delete README.md"));
    await waitFor(() => expect(deleteEntryMock).toHaveBeenCalledWith("proj-1", "README.md"));

    // Ctrl+Shift+F opens search and jumps to match
    fireEvent.keyDown(window, { key: "f", ctrlKey: true, shiftKey: true });
    const searchInput = await screen.findByLabelText("Search workspace files");
    fireEvent.change(searchInput, { target: { value: "token" } });
    fireEvent.submit(searchInput.closest("form")!);
    const matchBtn = await screen.findByText(":1");
    fireEvent.click(matchBtn.closest("button")!);
    await waitFor(() =>
      expect(screen.getByTestId("monaco-code-editor")).toHaveValue("export const token = 'abc';\n")
    );

    // Ctrl+P opens Quick Open and selects file
    fireEvent.keyDown(window, { key: "p", ctrlKey: true });
    const quickInput = await screen.findByLabelText("Quick open filename");
    fireEvent.change(quickInput, { target: { value: "README" } });
    const quickChoice = await screen.findByRole("button", { name: "README.md" });
    fireEvent.click(quickChoice);
    await waitFor(() =>
      expect(screen.getByTestId("monaco-code-editor")).toHaveValue("# BranchBox\n")
    );
  });

  it("handles binary files, readOnly preview banner, and 409 sleeping wake prompt", async () => {
    const onWakeProject = vi.fn(async () => {});
    const { rerender } = render(
      <WorkspaceIdeWorkbench
        projectId="proj-1"
        workspaceStatus="running"
        readOnly={true}
        onWakeProject={onWakeProject}
      />
    );

    expect(
      screen.getByText("Read-only preview — Save as Persistent Project to edit")
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("New file")).not.toBeInTheDocument();

    fireEvent.click(await screen.findByTitle("logo.png"));
    expect(await screen.findByText("Binary file preview unavailable in editor")).toBeInTheDocument();

    // Simulate 409 sleeping response from backend
    fetchTreeMock.mockRejectedValueOnce(
      new WorkspaceFileApiError(409, "Workspace container is sleeping")
    );
    rerender(
      <WorkspaceIdeWorkbench
        projectId="proj-2"
        workspaceStatus="sleeping"
        onWakeProject={onWakeProject}
      />
    );

    const wakeBtn = await screen.findByRole("button", { name: "Wake Workspace" });
    await act(async () => {
      fireEvent.click(wakeBtn);
    });
    expect(onWakeProject).toHaveBeenCalledTimes(1);
  });

  it("auto-opens ideFile at ideLine when linked from diagnostics", async () => {
    fetchContentMock.mockImplementation(async (_pid: string, path: string) => ({
      path,
      content: "line 1\nline 2\nline 3\n",
      mtime_ms: 1700000100000,
      size: 21,
      is_binary: false,
      language_hint: "python",
    }));

    render(
      <WorkspaceIdeWorkbench
        projectId="proj-1"
        workspaceStatus="running"
        ideFile="src/routes.py"
        ideLine={14}
      />
    );

    await waitFor(() =>
      expect(fetchContentMock).toHaveBeenCalledWith("proj-1", "src/routes.py")
    );
    const editor = await screen.findByTestId("monaco-code-editor");
    expect(editor).toHaveAttribute("data-path", "src/routes.py");
    expect(editor).toHaveValue("line 1\nline 2\nline 3\n");
  });
});
