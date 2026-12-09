import { apiFetch } from "./auth-client";
import type {
  WorkspaceDiffResponse,
  WorkspaceEntryType,
  WorkspaceFileContentResponse,
  WorkspaceFileCreateResponse,
  WorkspaceFileDeleteResponse,
  WorkspaceFileRenameResponse,
  WorkspaceFileWriteResponse,
  WorkspaceSearchResponse,
  WorkspaceTreeResponse,
} from "../components/types";

export class WorkspaceFileApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "WorkspaceFileApiError";
    this.status = status;
  }
}

async function readWorkspaceJson<T>(res: Response, fallbackMessage: string): Promise<T> {
  const raw = await res.text();
  let parsed: unknown = null;
  if (raw) {
    try {
      parsed = JSON.parse(raw);
    } catch {
      const preview = raw.replace(/\s+/g, " ").trim().slice(0, 140);
      if (!res.ok) {
        throw new WorkspaceFileApiError(
          res.status,
          preview ? `${fallbackMessage}: ${preview}` : fallbackMessage
        );
      }
      throw new WorkspaceFileApiError(res.status, `Unexpected non-JSON response: ${preview}`);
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
    throw new WorkspaceFileApiError(res.status, detail || fallbackMessage);
  }
  return (parsed ?? {}) as T;
}

export async function fetchWorkspaceTree(
  projectId: string,
  path = "",
  depth = 2
): Promise<WorkspaceTreeResponse> {
  const qs = new URLSearchParams();
  if (path) qs.set("path", path);
  qs.set("depth", String(depth));
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/files/tree?${qs.toString()}`
  );
  return readWorkspaceJson<WorkspaceTreeResponse>(res, "Failed to load workspace file tree.");
}

export async function fetchWorkspaceFileContent(
  projectId: string,
  path: string
): Promise<WorkspaceFileContentResponse> {
  const qs = new URLSearchParams({ path });
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/files/content?${qs.toString()}`
  );
  return readWorkspaceJson<WorkspaceFileContentResponse>(res, `Failed to load ${path}.`);
}

export async function saveWorkspaceFileContent(
  projectId: string,
  payload: { path: string; content: string; expected_mtime_ms?: number | null }
): Promise<WorkspaceFileWriteResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/files/content`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readWorkspaceJson<WorkspaceFileWriteResponse>(res, `Failed to save ${payload.path}.`);
}

export async function createWorkspaceEntry(
  projectId: string,
  payload: { path: string; type: WorkspaceEntryType; content?: string; overwrite?: boolean }
): Promise<WorkspaceFileCreateResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/files/create`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readWorkspaceJson<WorkspaceFileCreateResponse>(res, `Failed to create ${payload.path}.`);
}

export async function renameWorkspaceEntry(
  projectId: string,
  payload: { old_path: string; new_path: string }
): Promise<WorkspaceFileRenameResponse> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/files/rename`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readWorkspaceJson<WorkspaceFileRenameResponse>(
    res,
    `Failed to rename ${payload.old_path}.`
  );
}

export async function deleteWorkspaceEntry(
  projectId: string,
  path: string
): Promise<WorkspaceFileDeleteResponse> {
  const qs = new URLSearchParams({ path });
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/files?${qs.toString()}`,
    { method: "DELETE" }
  );
  return readWorkspaceJson<WorkspaceFileDeleteResponse>(res, `Failed to delete ${path}.`);
}

export async function searchWorkspaceFiles(
  projectId: string,
  query: string,
  maxResults = 100
): Promise<WorkspaceSearchResponse> {
  const qs = new URLSearchParams({ q: query, max_results: String(maxResults) });
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/files/search?${qs.toString()}`
  );
  return readWorkspaceJson<WorkspaceSearchResponse>(res, "Workspace search failed.");
}

export async function fetchWorkspaceFileDiff(
  projectId: string,
  path?: string
): Promise<WorkspaceDiffResponse> {
  const qs = new URLSearchParams();
  if (path) qs.set("path", path);
  const queryStr = qs.toString();
  const res = await apiFetch(
    `/api/projects/${encodeURIComponent(projectId)}/files/diff${queryStr ? `?${queryStr}` : ""}`
  );
  return readWorkspaceJson<WorkspaceDiffResponse>(res, "Failed to load Git diff.");
}
