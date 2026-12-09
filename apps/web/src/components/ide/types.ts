import type { WorkspaceDiffResponse } from "../types";

export interface OpenIdeTab {
  path: string;
  content: string;
  savedContent: string;
  mtimeMs: number | null;
  size: number;
  isBinary: boolean;
  languageHint: string;
  loading: boolean;
  error: string | null;
  isDirty: boolean;
  isDiffView: boolean;
  diffLoading: boolean;
  diffError: string | null;
  diffData: WorkspaceDiffResponse | null;
  revealLine?: number;
}
