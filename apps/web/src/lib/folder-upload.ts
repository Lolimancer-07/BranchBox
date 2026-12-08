"use client";

import { zip, type AsyncZippable, type AsyncZippableFile } from "fflate";
import { ensureCsrfToken } from "./auth-client";
import { getApiHttpBase, type SandboxSession, type SessionOverrides } from "../components/types";

export const MAX_UPLOAD_COMPRESSED_BYTES = 50 * 1024 * 1024;
export const MAX_UPLOAD_UNCOMPRESSED_BYTES = 200 * 1024 * 1024;
export const MAX_UPLOAD_FILES = 5000;

export const EXCLUDED_DIR_NAMES: ReadonlySet<string> = new Set([
  "node_modules",
  ".git",
  ".hg",
  ".svn",
  ".next",
  ".nuxt",
  ".svelte-kit",
  ".astro",
  "dist",
  "build",
  "out",
  "__pycache__",
  ".venv",
  "venv",
  ".pytest_cache",
  ".mypy_cache",
  ".ruff_cache",
  ".cache",
  "target",
  ".idea",
  ".vscode",
  "coverage",
  ".turbo",
]);

const ALLOWED_ENV_TEMPLATES: ReadonlySet<string> = new Set([
  ".env.example",
  ".env.sample",
  ".env.template",
]);

const EXCLUDED_EXACT_FILES: ReadonlySet<string> = new Set([".ds_store", "thumbs.db"]);
const EXCLUDED_FILE_EXTS: readonly string[] = [".log", ".pyc", ".pyo"];

const PRECOMPRESSED_EXTENSIONS: ReadonlySet<string> = new Set([
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".gif",
  ".woff2",
  ".mp4",
  ".pdf",
  ".wasm",
  ".gz",
]);

export class FolderUploadError extends Error {
  readonly code:
    | "empty"
    | "too_many_files"
    | "too_large_uncompressed"
    | "too_large_compressed"
    | "invalid_archive"
    | "aborted"
    | "upload_failed";
  readonly statusCode?: number;

  constructor(
    message: string,
    code: FolderUploadError["code"] = "upload_failed",
    statusCode?: number
  ) {
    super(message);
    this.name = "FolderUploadError";
    this.code = code;
    this.statusCode = statusCode;
  }
}

export interface CollectedFileEntry {
  relativePath: string;
  file: File;
}

export interface CollectedFolderSelection {
  kind: "folder";
  projectName: string;
  entries: CollectedFileEntry[];
  skippedCount: number;
  skippedDirs: string[];
  skippedEnvFiles: string[];
  totalScannedBytes: number;
}

export interface CollectedZipSelection {
  kind: "zip";
  projectName: string;
  zipFile: File;
  compressedBytes: number;
}

export type CollectedSelection = CollectedFolderSelection | CollectedZipSelection;

export interface PackedFolderArchive {
  zipBlob: Blob;
  projectName: string;
  includedCount: number;
  skippedCount: number;
  skippedDirs: string[];
  skippedEnvFiles: string[];
  uncompressedBytes: number;
  compressedBytes: number;
}

export interface FileSystemEntryLike {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  fullPath?: string;
}

export interface FileSystemFileEntryLike extends FileSystemEntryLike {
  isFile: true;
  file(successCallback: (file: File) => void, errorCallback?: (err: unknown) => void): void;
}

export interface FileSystemDirectoryReaderLike {
  readEntries(
    successCallback: (entries: FileSystemEntryLike[]) => void,
    errorCallback?: (err: unknown) => void
  ): void;
}

export interface FileSystemDirectoryEntryLike extends FileSystemEntryLike {
  isDirectory: true;
  createReader(): FileSystemDirectoryReaderLike;
}

type DataTransferItemWithEntry = Omit<DataTransferItem, "webkitGetAsEntry"> & {
  webkitGetAsEntry?: () => FileSystemEntryLike | null;
};

type FileWithRelPath = Omit<File, "webkitRelativePath"> & {
  webkitRelativePath?: string;
};

interface CompiledGitignoreRule {
  negated: boolean;
  dirOnly: boolean;
  anchored: boolean;
  matcher: RegExp;
}

export interface GitignoreMatcher {
  hasNegations: boolean;
  isIgnored(relPath: string, isDir: boolean): boolean;
}

function escapeRegexLiteral(ch: string): string {
  return ch.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function globPatternToRegex(pattern: string): RegExp {
  let out = "";
  let i = 0;
  while (i < pattern.length) {
    const ch = pattern[i];
    if (ch === "*") {
      if (pattern[i + 1] === "*") {
        if (pattern[i + 2] === "/") {
          out += "(?:.*/)?";
          i += 3;
          continue;
        }
        out += ".*";
        i += 2;
        continue;
      }
      out += "[^/]*";
      i += 1;
      continue;
    }
    if (ch === "?") {
      out += "[^/]";
      i += 1;
      continue;
    }
    if (ch === "[") {
      const closeIdx = pattern.indexOf("]", i + 1);
      if (closeIdx > i + 1) {
        out += pattern.slice(i, closeIdx + 1);
        i = closeIdx + 1;
        continue;
      }
    }
    out += escapeRegexLiteral(ch);
    i += 1;
  }
  return new RegExp(`^${out}$`);
}

function stripTrailingUnescapedSpaces(line: string): string {
  let end = line.length;
  while (end > 0 && (line[end - 1] === " " || line[end - 1] === "\r")) {
    if (line[end - 1] === " " && end >= 2 && line[end - 2] === "\\") {
      break;
    }
    end -= 1;
  }
  return line.slice(0, end).replace(/\\ /g, " ");
}

export function compileGitignore(rawContent: string): GitignoreMatcher {
  const rules: CompiledGitignoreRule[] = [];
  let hasNegations = false;

  for (const rawLine of rawContent.split("\n")) {
    let line = stripTrailingUnescapedSpaces(rawLine);
    if (!line || line.startsWith("#")) {
      continue;
    }
    if (line.startsWith("\\#") || line.startsWith("\\!")) {
      line = line.slice(1);
    }

    let negated = false;
    if (line.startsWith("!")) {
      negated = true;
      line = line.slice(1);
      if (!line) {
        continue;
      }
      hasNegations = true;
    }

    const dirOnly = line.endsWith("/");
    if (dirOnly) {
      line = line.replace(/\/+$/, "");
      if (!line) {
        continue;
      }
    }

    const leadingAnchored = line.startsWith("/");
    if (leadingAnchored) {
      line = line.replace(/^\/+/, "");
    }
    if (!line) {
      continue;
    }
    const anchored = leadingAnchored || line.includes("/");
    rules.push({
      negated,
      dirOnly,
      anchored,
      matcher: globPatternToRegex(line),
    });
  }

  return {
    hasNegations,
    isIgnored(rawPath: string, isDir: boolean): boolean {
      const norm = normalizeRelativePath(rawPath);
      if (!norm) {
        return false;
      }
      const segments = norm.split("/");
      let ignored = false;

      for (const rule of rules) {
        if (rule.dirOnly && !isDir) {
          // A file inside an ignored directory inherits directory exclusion
          let dirMatched = false;
          for (let i = 0; i < segments.length - 1; i += 1) {
            const prefix = segments.slice(0, i + 1).join("/");
            const target = rule.anchored ? prefix : segments[i];
            if (rule.matcher.test(target)) {
              dirMatched = true;
              break;
            }
          }
          if (dirMatched) {
            ignored = !rule.negated;
          }
          continue;
        }

        if (rule.anchored) {
          if (rule.matcher.test(norm)) {
            ignored = !rule.negated;
          }
        } else {
          const basename = segments[segments.length - 1];
          if (rule.matcher.test(basename)) {
            ignored = !rule.negated;
          } else if (!isDir) {
            for (let i = 0; i < segments.length - 1; i += 1) {
              if (rule.matcher.test(segments[i])) {
                ignored = !rule.negated;
                break;
              }
            }
          }
        }
      }
      return ignored;
    },
  };
}

export function normalizeRelativePath(rawPath: string): string {
  const parts = rawPath
    .replace(/\\/g, "/")
    .split("/")
    .map((s) => s.trim())
    .filter((s) => s.length > 0 && s !== ".");
  return parts.join("/");
}

export function deriveProjectNameFromZipName(filename: string): string {
  const stripped = filename.trim().replace(/\.zip$/i, "");
  return stripped || "local-project";
}

export function isEnvSecretFilename(basename: string): boolean {
  const lower = basename.trim().toLowerCase();
  if (ALLOWED_ENV_TEMPLATES.has(lower)) {
    return false;
  }
  return lower === ".env" || lower.startsWith(".env.");
}

export function isHardExcludedFile(basename: string): { excluded: boolean; isEnvSecret: boolean } {
  const lower = basename.trim().toLowerCase();
  if (!lower) {
    return { excluded: true, isEnvSecret: false };
  }
  if (isEnvSecretFilename(lower)) {
    return { excluded: true, isEnvSecret: true };
  }
  if (EXCLUDED_EXACT_FILES.has(lower)) {
    return { excluded: true, isEnvSecret: false };
  }
  if (EXCLUDED_FILE_EXTS.some((ext) => lower.endsWith(ext))) {
    return { excluded: true, isEnvSecret: false };
  }
  return { excluded: false, isEnvSecret: false };
}

function validateZipSelection(file: File): CollectedZipSelection {
  if (file.size === 0) {
    throw new FolderUploadError("Selected .zip archive is empty.", "invalid_archive");
  }
  if (file.size > MAX_UPLOAD_COMPRESSED_BYTES) {
    throw new FolderUploadError(
      `Archive "${file.name}" is ${formatBytes(file.size)}, which exceeds the ${formatBytes(MAX_UPLOAD_COMPRESSED_BYTES)} upload limit.`,
      "too_large_compressed"
    );
  }
  return {
    kind: "zip",
    projectName: deriveProjectNameFromZipName(file.name),
    zipFile: file,
    compressedBytes: file.size,
  };
}

async function readAllDirectoryEntries(
  reader: FileSystemDirectoryReaderLike
): Promise<FileSystemEntryLike[]> {
  const entries: FileSystemEntryLike[] = [];
  while (true) {
    const batch = await new Promise<FileSystemEntryLike[]>((resolve, reject) => {
      reader.readEntries(resolve, reject);
    });
    if (!batch || batch.length === 0) {
      break;
    }
    entries.push(...batch);
  }
  return entries;
}

function readFileFromEntry(entry: FileSystemFileEntryLike): Promise<File> {
  return new Promise((resolve, reject) => {
    entry.file(resolve, reject);
  });
}

async function traverseDirectoryEntry(
  dirEntry: FileSystemDirectoryEntryLike,
  relPrefix: string,
  state: {
    entries: CollectedFileEntry[];
    skippedDirs: Set<string>;
    skippedCount: number;
    skippedEnvFiles: string[];
    totalScannedBytes: number;
    gitignore?: GitignoreMatcher | null;
  }
): Promise<void> {
  const children = await readAllDirectoryEntries(dirEntry.createReader());

  if (relPrefix === "" && state.gitignore === undefined) {
    const rootGitignore = children.find((c) => c.isFile && c.name === ".gitignore");
    if (rootGitignore) {
      try {
        const giFile = await readFileFromEntry(rootGitignore as FileSystemFileEntryLike);
        state.gitignore = compileGitignore(await giFile.text());
      } catch {
        state.gitignore = null;
      }
    } else {
      state.gitignore = null;
    }
  }

  for (const child of children) {
    const relPath = relPrefix ? `${relPrefix}/${child.name}` : child.name;
    if (child.isDirectory) {
      if (EXCLUDED_DIR_NAMES.has(child.name)) {
        state.skippedDirs.add(child.name);
        state.skippedCount += 1;
        continue;
      }
      if (state.gitignore && !state.gitignore.hasNegations && state.gitignore.isIgnored(relPath, true)) {
        state.skippedDirs.add(relPath);
        state.skippedCount += 1;
        continue;
      }
      await traverseDirectoryEntry(child as FileSystemDirectoryEntryLike, relPath, state);
      continue;
    }
    if (child.isFile) {
      const hardCheck = isHardExcludedFile(child.name);
      if (hardCheck.excluded) {
        state.skippedCount += 1;
        if (hardCheck.isEnvSecret) {
          state.skippedEnvFiles.push(relPath);
        }
        continue;
      }
      if (relPath !== ".gitignore" && state.gitignore?.isIgnored(relPath, false)) {
        state.skippedCount += 1;
        continue;
      }
      const file = await readFileFromEntry(child as FileSystemFileEntryLike);
      state.totalScannedBytes += file.size;
      state.entries.push({ relativePath: relPath, file });
    }
  }
}

async function applyRootGitignoreFilter(
  candidates: CollectedFileEntry[],
  skippedCountInitial: number
): Promise<{ entries: CollectedFileEntry[]; skippedCount: number }> {
  const gitignoreEntry = candidates.find((e) => e.relativePath === ".gitignore");
  if (!gitignoreEntry) {
    return { entries: candidates, skippedCount: skippedCountInitial };
  }
  let gitignoreText = "";
  try {
    gitignoreText = await gitignoreEntry.file.text();
  } catch {
    return { entries: candidates, skippedCount: skippedCountInitial };
  }
  const matcher = compileGitignore(gitignoreText);
  const kept: CollectedFileEntry[] = [];
  let skippedCount = skippedCountInitial;

  for (const entry of candidates) {
    if (entry.relativePath === ".gitignore") {
      kept.push(entry);
      continue;
    }
    if (matcher.isIgnored(entry.relativePath, false)) {
      skippedCount += 1;
      continue;
    }
    kept.push(entry);
  }
  return { entries: kept, skippedCount };
}

export async function collectFileListEntries(fileList: FileList | File[]): Promise<CollectedSelection> {
  const files = Array.from(fileList);
  if (files.length === 0) {
    throw new FolderUploadError("No files were selected.", "empty");
  }

  const firstRel = (files[0] as FileWithRelPath).webkitRelativePath || "";
  if (files.length === 1 && !firstRel && files[0].name.toLowerCase().endsWith(".zip")) {
    return validateZipSelection(files[0]);
  }

  const rawSegmentsList = files.map((f) => {
    const rawRel = (f as FileWithRelPath).webkitRelativePath || f.name;
    return normalizeRelativePath(rawRel).split("/").filter(Boolean);
  });

  // Determine shared top-level directory from webkitdirectory selection (even if all files inside get filtered)
  const firstTop = rawSegmentsList[0]?.length > 1 ? rawSegmentsList[0][0] : "";
  const allShareTop =
    firstTop !== "" &&
    rawSegmentsList.every((segs) => segs.length > 1 && segs[0] === firstTop);

  const projectName = allShareTop ? firstTop : "local-project";
  const candidates: CollectedFileEntry[] = [];
  const skippedDirs = new Set<string>();
  const skippedEnvFiles: string[] = [];
  let skippedCount = 0;
  let totalScannedBytes = 0;

  for (let idx = 0; idx < files.length; idx += 1) {
    const file = files[idx];
    const segs = allShareTop ? rawSegmentsList[idx].slice(1) : rawSegmentsList[idx];
    if (segs.length === 0) {
      continue;
    }
    const dirSegments = segs.slice(0, -1);
    const matchedExcludedDir = dirSegments.find((d) => EXCLUDED_DIR_NAMES.has(d));
    if (matchedExcludedDir) {
      skippedDirs.add(matchedExcludedDir);
      skippedCount += 1;
      continue;
    }
    const relPath = segs.join("/");
    const filename = segs[segs.length - 1];
    const hardCheck = isHardExcludedFile(filename);
    if (hardCheck.excluded) {
      skippedCount += 1;
      if (hardCheck.isEnvSecret) {
        skippedEnvFiles.push(relPath);
      }
      continue;
    }
    totalScannedBytes += file.size;
    candidates.push({ relativePath: relPath, file });
  }

  const filtered = await applyRootGitignoreFilter(candidates, skippedCount);
  if (filtered.entries.length === 0) {
    throw new FolderUploadError(
      "No deployable project files remained after skipping excluded directories and secrets.",
      "empty"
    );
  }
  return {
    kind: "folder",
    projectName,
    entries: filtered.entries,
    skippedCount: filtered.skippedCount,
    skippedDirs: Array.from(skippedDirs),
    skippedEnvFiles,
    totalScannedBytes,
  };
}

export async function collectDroppedEntries(
  dataTransfer: Pick<DataTransfer, "items" | "files">
): Promise<CollectedSelection> {
  const items = Array.from(dataTransfer.items ?? []) as DataTransferItemWithEntry[];
  const rawEntries: FileSystemEntryLike[] = [];
  for (const item of items) {
    if (item.kind && item.kind !== "file") {
      continue;
    }
    const entry = typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null;
    if (entry) {
      rawEntries.push(entry);
    }
  }

  if (rawEntries.length === 0) {
    if (dataTransfer.files && dataTransfer.files.length > 0) {
      return collectFileListEntries(dataTransfer.files);
    }
    throw new FolderUploadError("Drop a project folder or a .zip archive to continue.", "empty");
  }

  // Single dropped .zip file passes straight through without re-zipping
  if (rawEntries.length === 1 && rawEntries[0].isFile && rawEntries[0].name.toLowerCase().endsWith(".zip")) {
    const file = await readFileFromEntry(rawEntries[0] as FileSystemFileEntryLike);
    return validateZipSelection(file);
  }

  const state = {
    entries: [] as CollectedFileEntry[],
    skippedDirs: new Set<string>(),
    skippedCount: 0,
    skippedEnvFiles: [] as string[],
    totalScannedBytes: 0,
    gitignore: undefined as GitignoreMatcher | null | undefined,
  };

  let projectName = "local-project";
  if (rawEntries.length === 1 && rawEntries[0].isDirectory) {
    const rootDir = rawEntries[0] as FileSystemDirectoryEntryLike;
    projectName = rootDir.name || "local-project";
    if (EXCLUDED_DIR_NAMES.has(rootDir.name)) {
      throw new FolderUploadError(
        `Folder "${rootDir.name}" is an excluded build/dependency directory. Drop the project root folder instead.`,
        "empty"
      );
    }
    await traverseDirectoryEntry(rootDir, "", state);
  } else {
    for (const entry of rawEntries) {
      if (entry.isDirectory) {
        if (EXCLUDED_DIR_NAMES.has(entry.name)) {
          state.skippedDirs.add(entry.name);
          state.skippedCount += 1;
          continue;
        }
        await traverseDirectoryEntry(entry as FileSystemDirectoryEntryLike, entry.name, state);
      } else if (entry.isFile) {
        const hardCheck = isHardExcludedFile(entry.name);
        if (hardCheck.excluded) {
          state.skippedCount += 1;
          if (hardCheck.isEnvSecret) {
            state.skippedEnvFiles.push(entry.name);
          }
          continue;
        }
        const file = await readFileFromEntry(entry as FileSystemFileEntryLike);
        state.totalScannedBytes += file.size;
        state.entries.push({ relativePath: entry.name, file });
      }
    }
  }

  const filtered = await applyRootGitignoreFilter(state.entries, state.skippedCount);
  if (filtered.entries.length === 0) {
    throw new FolderUploadError(
      "No deployable project files remained after skipping excluded directories and secrets.",
      "empty"
    );
  }

  return {
    kind: "folder",
    projectName,
    entries: filtered.entries,
    skippedCount: filtered.skippedCount,
    skippedDirs: Array.from(state.skippedDirs),
    skippedEnvFiles: state.skippedEnvFiles,
    totalScannedBytes: state.totalScannedBytes,
  };
}

function getCompressionLevel(relPath: string): 0 | 6 {
  const lower = relPath.toLowerCase();
  const dotIdx = lower.lastIndexOf(".");
  if (dotIdx !== -1 && PRECOMPRESSED_EXTENSIONS.has(lower.slice(dotIdx))) {
    return 0;
  }
  return 6;
}

export async function packFolderToZip(
  selection: CollectedFolderSelection,
  options?: { signal?: AbortSignal }
): Promise<PackedFolderArchive> {
  if (selection.entries.length === 0) {
    throw new FolderUploadError("Folder contains no deployable files to upload.", "empty");
  }
  if (selection.entries.length > MAX_UPLOAD_FILES) {
    throw new FolderUploadError(
      `Selected folder contains ${selection.entries.length.toLocaleString()} files, exceeding the ${MAX_UPLOAD_FILES.toLocaleString()}-file limit. Add large data directories to .gitignore.`,
      "too_many_files"
    );
  }

  const zipInput: AsyncZippable = {};
  let uncompressedBytes = 0;

  for (const entry of selection.entries) {
    if (options?.signal?.aborted) {
      throw new FolderUploadError("Folder packing cancelled.", "aborted");
    }
    const normPath = normalizeRelativePath(entry.relativePath);
    if (!normPath) {
      continue;
    }
    const buf = await entry.file.arrayBuffer();
    uncompressedBytes += buf.byteLength;
    if (uncompressedBytes > MAX_UPLOAD_UNCOMPRESSED_BYTES) {
      throw new FolderUploadError(
        `Total uncompressed size exceeds the ${formatBytes(MAX_UPLOAD_UNCOMPRESSED_BYTES)} limit. Add heavy assets or build artifacts to .gitignore.`,
        "too_large_uncompressed"
      );
    }
    const tuple: AsyncZippableFile = [new Uint8Array(buf), { level: getCompressionLevel(normPath) }];
    zipInput[normPath] = tuple;
  }

  if (options?.signal?.aborted) {
    throw new FolderUploadError("Folder packing cancelled.", "aborted");
  }

  const zipped = await new Promise<Uint8Array>((resolve, reject) => {
    zip(zipInput, (err, data) => {
      if (err) {
        reject(new FolderUploadError(`Failed to create ZIP archive: ${err.message}`, "upload_failed"));
        return;
      }
      resolve(data);
    });
  });

  if (options?.signal?.aborted) {
    throw new FolderUploadError("Folder packing cancelled.", "aborted");
  }

  if (zipped.byteLength > MAX_UPLOAD_COMPRESSED_BYTES) {
    throw new FolderUploadError(
      `Compressed archive is ${formatBytes(zipped.byteLength)}, exceeding the ${formatBytes(MAX_UPLOAD_COMPRESSED_BYTES)} upload limit.`,
      "too_large_compressed"
    );
  }

  const zipBlob = new Blob([zipped.slice() as Uint8Array<ArrayBuffer>], {
    type: "application/zip",
  });

  return {
    zipBlob,
    projectName: selection.projectName,
    includedCount: Object.keys(zipInput).length,
    skippedCount: selection.skippedCount,
    skippedDirs: selection.skippedDirs,
    skippedEnvFiles: selection.skippedEnvFiles,
    uncompressedBytes,
    compressedBytes: zipBlob.size,
  };
}

export async function uploadProjectArchive(params: {
  archive: Blob;
  projectName: string;
  overrides?: SessionOverrides | null;
  onProgress?: (percent: number) => void;
  signal?: AbortSignal;
}): Promise<SandboxSession> {
  const { archive, projectName, overrides, onProgress, signal } = params;
  if (archive.size > MAX_UPLOAD_COMPRESSED_BYTES) {
    throw new FolderUploadError(
      `Archive size (${formatBytes(archive.size)}) exceeds the ${formatBytes(MAX_UPLOAD_COMPRESSED_BYTES)} upload limit.`,
      "too_large_compressed",
      413
    );
  }
  if (signal?.aborted) {
    throw new FolderUploadError("Upload cancelled.", "aborted");
  }

  const safeSlug = projectName
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "") || "local-project";

  const form = new FormData();
  form.append("archive", archive, `${safeSlug}.zip`);
  if (projectName.trim()) {
    form.append("project_name", projectName.trim());
  }
  if (overrides) {
    form.append("overrides_json", JSON.stringify(overrides));
  }

  const csrfToken = await ensureCsrfToken();
  const targetUrl = `${getApiHttpBase()}/api/sessions/upload`;

  if (typeof XMLHttpRequest !== "undefined") {
    return await new Promise<SandboxSession>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      let settled = false;

      const onAbortSignal = () => {
        if (!settled) {
          xhr.abort();
        }
      };
      if (signal) {
        if (signal.aborted) {
          reject(new FolderUploadError("Upload cancelled.", "aborted"));
          return;
        }
        signal.addEventListener("abort", onAbortSignal, { once: true });
      }

      const cleanup = () => {
        signal?.removeEventListener("abort", onAbortSignal);
      };

      xhr.open("POST", targetUrl, true);
      xhr.withCredentials = true;
      if (csrfToken) {
        xhr.setRequestHeader("X-CSRF-Token", csrfToken);
      }

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && ev.total > 0) {
          const pct = Math.min(100, Math.max(0, Math.round((ev.loaded / ev.total) * 100)));
          onProgress?.(pct);
        }
      };

      xhr.onabort = () => {
        settled = true;
        cleanup();
        reject(new FolderUploadError("Upload cancelled.", "aborted"));
      };

      xhr.onerror = () => {
        settled = true;
        cleanup();
        reject(new FolderUploadError("Network error while uploading project archive.", "upload_failed"));
      };

      xhr.onload = () => {
        settled = true;
        cleanup();
        const raw = xhr.responseText || "";
        let parsed: unknown = null;
        if (raw) {
          try {
            parsed = JSON.parse(raw);
          } catch {
            parsed = null;
          }
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          onProgress?.(100);
          resolve((parsed ?? {}) as SandboxSession);
          return;
        }
        const detail =
          parsed &&
          typeof parsed === "object" &&
          "detail" in parsed &&
          typeof (parsed as { detail?: unknown }).detail === "string"
            ? (parsed as { detail: string }).detail
            : `Upload failed (HTTP ${xhr.status}).`;
        const code =
          xhr.status === 413
            ? "too_large_compressed"
            : xhr.status === 400
            ? "invalid_archive"
            : "upload_failed";
        reject(new FolderUploadError(detail, code, xhr.status));
      };

      xhr.send(form);
    });
  }

  const headers = new Headers();
  if (csrfToken) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const res = await fetch(targetUrl, {
    method: "POST",
    body: form,
    headers,
    credentials: "include",
    signal,
  });
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = null;
  }
  if (!res.ok) {
    const detail =
      parsed &&
      typeof parsed === "object" &&
      "detail" in parsed &&
      typeof (parsed as { detail?: unknown }).detail === "string"
        ? (parsed as { detail: string }).detail
        : `Upload failed (HTTP ${res.status}).`;
    throw new FolderUploadError(detail, "upload_failed", res.status);
  }
  onProgress?.(100);
  return (parsed ?? {}) as SandboxSession;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
