"use client";

import { ensureCsrfToken } from "./auth-client";
import { getApiHttpBase, type SandboxSession, type SessionOverrides } from "../components/types";

export const MAX_UPLOAD_COMPRESSED_BYTES = 50 * 1024 * 1024;
export const MAX_UPLOAD_UNCOMPRESSED_BYTES = 200 * 1024 * 1024;
export const MAX_UPLOAD_FILES = 5000;
export const STORE_ONLY_SOURCE_THRESHOLD_BYTES = 25 * 1024 * 1024;
export const PER_FILE_READ_TIMEOUT_MS = 8000;
const SCAN_BATCH_SIZE = 16;
const PACK_BATCH_SIZE = 8;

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
  ".h5",
  ".keras",
  ".onnx",
  ".pt",
  ".bin",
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
  skippedUnreadableCount: number;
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
  skippedUnreadableCount: number;
  skippedDirs: string[];
  skippedEnvFiles: string[];
  uncompressedBytes: number;
  compressedBytes: number;
  usedStoreOnly: boolean;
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

function throwIfAborted(signal?: AbortSignal, message = "Operation cancelled."): void {
  if (signal?.aborted) {
    throw new FolderUploadError(message, "aborted");
  }
}

function yieldToEventLoop(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

async function runWithTimeout<T>(
  promise: Promise<T>,
  timeoutMs: number,
  label: string
): Promise<T> {
  let timerId: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_, reject) => {
        timerId = setTimeout(() => {
          reject(new Error(`Timed out reading ${label} after ${timeoutMs}ms`));
        }, timeoutMs);
      }),
    ]);
  } finally {
    if (timerId !== undefined) {
      clearTimeout(timerId);
    }
  }
}

async function readAllDirectoryEntries(
  reader: FileSystemDirectoryReaderLike,
  signal?: AbortSignal
): Promise<FileSystemEntryLike[]> {
  const entries: FileSystemEntryLike[] = [];
  while (true) {
    throwIfAborted(signal, "Folder scanning cancelled.");
    const batch = await runWithTimeout(
      new Promise<FileSystemEntryLike[]>((resolve, reject) => {
        reader.readEntries(resolve, reject);
      }),
      PER_FILE_READ_TIMEOUT_MS,
      "directory entries"
    );
    if (!batch || batch.length === 0) {
      break;
    }
    entries.push(...batch);
  }
  return entries;
}

function readFileFromEntry(entry: FileSystemFileEntryLike): Promise<File> {
  return runWithTimeout(
    new Promise((resolve, reject) => {
      entry.file(resolve, reject);
    }),
    PER_FILE_READ_TIMEOUT_MS,
    entry.name || "entry"
  );
}

async function readFileFromEntrySafe(entry: FileSystemFileEntryLike): Promise<File | null> {
  try {
    return await readFileFromEntry(entry);
  } catch {
    return null;
  }
}

async function readArrayBufferSafe(file: File): Promise<Uint8Array | null> {
  try {
    const buf = await runWithTimeout(file.arrayBuffer(), PER_FILE_READ_TIMEOUT_MS, file.name);
    return new Uint8Array(buf);
  } catch {
    return null;
  }
}

async function readDirectoryChildren(
  dir: FileSystemDirectoryEntryLike,
  signal?: AbortSignal
): Promise<FileSystemEntryLike[] | null> {
  try {
    return await readAllDirectoryEntries(dir.createReader(), signal);
  } catch (err) {
    if (err instanceof FolderUploadError && err.code === "aborted") throw err;
    return null;
  }
}

async function applyRootGitignoreFilter(
  candidates: CollectedFileEntry[],
  skippedCountInitial: number,
  signal?: AbortSignal
): Promise<{ entries: CollectedFileEntry[]; skippedCount: number }> {
  throwIfAborted(signal, "Folder scanning cancelled.");
  const gitignoreEntry = candidates.find((e) => e.relativePath === ".gitignore");
  if (!gitignoreEntry) {
    return { entries: candidates, skippedCount: skippedCountInitial };
  }
  let gitignoreText = "";
  try {
    gitignoreText = await runWithTimeout(
      gitignoreEntry.file.text(),
      PER_FILE_READ_TIMEOUT_MS,
      ".gitignore"
    );
  } catch {
    return { entries: candidates, skippedCount: skippedCountInitial };
  }
  const matcher = compileGitignore(gitignoreText);
  const kept: CollectedFileEntry[] = [];
  let skippedCount = skippedCountInitial;

  for (const entry of candidates) {
    throwIfAborted(signal, "Folder scanning cancelled.");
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

export async function collectFileListEntries(
  fileList: FileList | File[],
  options?: { signal?: AbortSignal }
): Promise<CollectedSelection> {
  throwIfAborted(options?.signal, "Folder scanning cancelled.");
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
    throwIfAborted(options?.signal, "Folder scanning cancelled.");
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

  const filtered = await applyRootGitignoreFilter(candidates, skippedCount, options?.signal);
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
    skippedUnreadableCount: 0,
    skippedDirs: Array.from(skippedDirs),
    skippedEnvFiles,
    totalScannedBytes,
  };
}

export async function collectDroppedEntries(
  dataTransfer: Pick<DataTransfer, "items" | "files">,
  options?: { signal?: AbortSignal }
): Promise<CollectedSelection> {
  const signal = options?.signal;
  throwIfAborted(signal, "Folder scanning cancelled.");
  const items = Array.from(dataTransfer.items ?? []) as DataTransferItemWithEntry[];
  const rawEntries: FileSystemEntryLike[] = [];
  const looseFallbackFiles: File[] = [];
  for (const item of items) {
    if (item.kind && item.kind !== "file") {
      continue;
    }
    const entry = typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null;
    if (entry) {
      rawEntries.push(entry);
    } else if (typeof item.getAsFile === "function") {
      const fallbackFile = item.getAsFile();
      if (fallbackFile) {
        looseFallbackFiles.push(fallbackFile);
      }
    }
  }

  if (rawEntries.length === 0) {
    if (dataTransfer.files && dataTransfer.files.length > 0) {
      return collectFileListEntries(dataTransfer.files, { signal });
    }
    if (looseFallbackFiles.length > 0) {
      return collectFileListEntries(looseFallbackFiles, { signal });
    }
    throw new FolderUploadError("Drop a project folder or a .zip archive to continue.", "empty");
  }

  // Single dropped .zip file passes straight through without re-zipping
  if (rawEntries.length === 1 && rawEntries[0].isFile && rawEntries[0].name.toLowerCase().endsWith(".zip")) {
    const file = await readFileFromEntry(rawEntries[0] as FileSystemFileEntryLike);
    return validateZipSelection(file);
  }

  let projectName = "local-project";
  let rootEntries = rawEntries;
  let skippedCount = 0;
  let skippedUnreadableCount = 0;
  const skippedDirs = new Set<string>();
  const skippedEnvFiles: string[] = [];
  if (rawEntries.length === 1 && rawEntries[0].isDirectory) {
    const rootDir = rawEntries[0] as FileSystemDirectoryEntryLike;
    projectName = rootDir.name || "local-project";
    if (EXCLUDED_DIR_NAMES.has(rootDir.name)) {
      throw new FolderUploadError(
        `Folder "${rootDir.name}" is an excluded build/dependency directory. Drop the project root folder instead.`,
        "empty"
      );
    }
    rootEntries = (await readDirectoryChildren(rootDir, signal)) ?? [];
  }

  const rootIgnore = rootEntries.find((entry) => entry.isFile && entry.name === ".gitignore");
  let matcher: GitignoreMatcher | null = null;
  if (rootIgnore) {
    try {
      const file = await readFileFromEntry(rootIgnore as FileSystemFileEntryLike);
      matcher = compileGitignore(await runWithTimeout(file.text(), PER_FILE_READ_TIMEOUT_MS, ".gitignore"));
    } catch {
      // Retry filtering if the file becomes readable during collection.
    }
  }

  const pending: { relativePath: string; entry: FileSystemFileEntryLike }[] = [];
  async function visit(children: FileSystemEntryLike[], prefix: string): Promise<void> {
    for (const child of children) {
      throwIfAborted(signal, "Folder scanning cancelled.");
      const relativePath = prefix + child.name;
      if (child.isDirectory) {
        const hardExcluded = EXCLUDED_DIR_NAMES.has(child.name);
        if (hardExcluded || (matcher && !matcher.hasNegations && matcher.isIgnored(relativePath, true))) {
          skippedDirs.add(hardExcluded ? child.name : relativePath);
          skippedCount++;
          continue;
        }
        const nested = await readDirectoryChildren(child as FileSystemDirectoryEntryLike, signal);
        if (nested) {
          await visit(nested, relativePath + "/");
        } else {
          skippedUnreadableCount++;
          skippedCount++;
        }
      } else if (child.isFile) {
        const hardCheck = isHardExcludedFile(child.name);
        if (hardCheck.excluded || (relativePath !== ".gitignore" && matcher?.isIgnored(relativePath, false))) {
          if (hardCheck.isEnvSecret) skippedEnvFiles.push(relativePath);
          skippedCount++;
          continue;
        }
        pending.push({ relativePath, entry: child as FileSystemFileEntryLike });
      }
    }
  }

  await visit(rootEntries, "");
  let totalScannedBytes = 0;
  const entries: CollectedFileEntry[] = [];
  for (let start = 0; start < pending.length; start += SCAN_BATCH_SIZE) {
    throwIfAborted(signal, "Folder scanning cancelled.");
    const batch = pending.slice(start, start + SCAN_BATCH_SIZE);
    const files = await Promise.all(batch.map(({ entry }) => readFileFromEntrySafe(entry)));
    for (const [index, file] of files.entries()) {
      if (file) {
        totalScannedBytes += file.size;
        entries.push({ relativePath: batch[index].relativePath, file });
      } else {
        skippedUnreadableCount++;
        skippedCount++;
      }
    }
  }
  throwIfAborted(signal, "Folder scanning cancelled.");
  const filtered = rootIgnore && !matcher
    ? await applyRootGitignoreFilter(entries, skippedCount, signal)
    : { entries, skippedCount };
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
    skippedUnreadableCount,
    skippedDirs: Array.from(skippedDirs),
    skippedEnvFiles,
    totalScannedBytes,
  };
}

function isPrecompressedPath(relPath: string): boolean {
  const lower = relPath.toLowerCase();
  const dotIdx = lower.lastIndexOf(".");
  return dotIdx !== -1 && PRECOMPRESSED_EXTENSIONS.has(lower.slice(dotIdx));
}

function buildSizeOffenderHint(
  dirBytes: Map<string, number>,
  largestFile: { path: string; bytes: number } | null
): string {
  let topDir: { name: string; bytes: number } | null = null;
  for (const [name, bytes] of dirBytes.entries()) {
    if (!topDir || bytes > topDir.bytes) {
      topDir = { name, bytes };
    }
  }
  const hints: string[] = [];
  if (topDir && topDir.bytes > 0) {
    hints.push(`largest folder '${topDir.name}' (${formatBytes(topDir.bytes)})`);
  }
  if (largestFile && largestFile.bytes > 0) {
    hints.push(`largest file '${largestFile.path}' (${formatBytes(largestFile.bytes)})`);
  }
  return hints.length > 0 ? ` Largest items: ${hints.join(", ")}.` : "";
}

export async function packFolderToZip(
  selection: CollectedFolderSelection,
  options?: {
    signal?: AbortSignal;
    onPackProgress?: (processedFiles: number, totalFiles: number) => void;
  }
): Promise<PackedFolderArchive> {
  const signal = options?.signal;
  throwIfAborted(signal, "Folder packing cancelled.");

  if (selection.entries.length === 0) {
    throw new FolderUploadError("Folder contains no deployable files to upload.", "empty");
  }
  if (selection.entries.length > MAX_UPLOAD_FILES) {
    throw new FolderUploadError(
      `Selected folder contains ${selection.entries.length.toLocaleString()} files, exceeding the ${MAX_UPLOAD_FILES.toLocaleString()}-file limit. Add large data directories to .gitignore.`,
      "too_many_files"
    );
  }

  const normalizedEntries: Array<{ normPath: string; file: File }> = [];
  let estimatedSourceBytes = 0;
  const estimatedDirBytes = new Map<string, number>();
  let estimatedLargestFile: { path: string; bytes: number } | null = null;
  for (const entry of selection.entries) {
    const normPath = normalizeRelativePath(entry.relativePath);
    if (!normPath) {
      continue;
    }
    normalizedEntries.push({ normPath, file: entry.file });
    const fSize = Number.isFinite(entry.file.size) && entry.file.size > 0 ? entry.file.size : 0;
    if (fSize > 0) {
      estimatedSourceBytes += fSize;
      const topSegment = normPath.includes("/") ? normPath.split("/", 1)[0] : normPath;
      estimatedDirBytes.set(topSegment, (estimatedDirBytes.get(topSegment) ?? 0) + fSize);
      if (!estimatedLargestFile || fSize > estimatedLargestFile.bytes) {
        estimatedLargestFile = { path: normPath, bytes: fSize };
      }
    }
  }

  if (normalizedEntries.length === 0) {
    throw new FolderUploadError("Folder contains no deployable files to upload.", "empty");
  }

  if (estimatedSourceBytes > MAX_UPLOAD_UNCOMPRESSED_BYTES) {
    const hint = buildSizeOffenderHint(estimatedDirBytes, estimatedLargestFile);
    throw new FolderUploadError(
      `Total uncompressed size (${formatBytes(estimatedSourceBytes)}) exceeds the ${formatBytes(MAX_UPLOAD_UNCOMPRESSED_BYTES)} limit.${hint} Add heavy assets or build artifacts to .gitignore.`,
      "too_large_uncompressed"
    );
  }

  const useStoreOnly = estimatedSourceBytes <= STORE_ONLY_SOURCE_THRESHOLD_BYTES;
  const totalFiles = normalizedEntries.length;

  const { Zip, ZipDeflate, ZipPassThrough } = await import("fflate");
  const zipChunks: BlobPart[] = [];
  let streamError: Error | null = null;
  const zipStream = new Zip((err, data) => {
    if (err) {
      streamError = err instanceof Error ? err : new Error(String(err));
      return;
    }
    if (data && data.byteLength > 0) {
      zipChunks.push(data as unknown as BlobPart);
    }
  });

  let uncompressedBytes = 0;
  let includedCount = 0;
  let processedCount = 0;
  let skippedUnreadableCount = selection.skippedUnreadableCount ?? 0;
  const dirBytes = new Map<string, number>();
  let largestFile: { path: string; bytes: number } | null = null;

  let lastYield = performance.now();
  for (let start = 0; start < totalFiles; start += PACK_BATCH_SIZE) {
    throwIfAborted(signal, "Folder packing cancelled.");
    const batch = normalizedEntries.slice(start, start + PACK_BATCH_SIZE);
    const buffers = await Promise.all(batch.map((item) => readArrayBufferSafe(item.file)));
    throwIfAborted(signal, "Folder packing cancelled.");

    for (let i = 0; i < batch.length; i += 1) {
      const { normPath } = batch[i];
      const bytes = buffers[i];
      processedCount += 1;

      if (!bytes) {
        skippedUnreadableCount += 1;
        continue;
      }

      uncompressedBytes += bytes.byteLength;
      const topSegment = normPath.includes("/") ? normPath.split("/", 1)[0] : normPath;
      dirBytes.set(topSegment, (dirBytes.get(topSegment) ?? 0) + bytes.byteLength);
      if (!largestFile || bytes.byteLength > largestFile.bytes) {
        largestFile = { path: normPath, bytes: bytes.byteLength };
      }

      if (uncompressedBytes > MAX_UPLOAD_UNCOMPRESSED_BYTES) {
        zipStream.terminate();
        const hint = buildSizeOffenderHint(dirBytes, largestFile);
        throw new FolderUploadError(
          `Total uncompressed size exceeds the ${formatBytes(MAX_UPLOAD_UNCOMPRESSED_BYTES)} limit.${hint} Add heavy assets or build artifacts to .gitignore.`,
          "too_large_uncompressed"
        );
      }

      const fileStream =
        useStoreOnly || isPrecompressedPath(normPath)
          ? new ZipPassThrough(normPath)
          : new ZipDeflate(normPath, { level: 1 });
      zipStream.add(fileStream);
      fileStream.push(bytes, true);
      includedCount += 1;

      if (streamError) {
        zipStream.terminate();
        throw new FolderUploadError(
          `Failed to create ZIP archive: ${(streamError as Error).message}`,
          "upload_failed"
        );
      }
    }

    options?.onPackProgress?.(processedCount, totalFiles);
    throwIfAborted(signal, "Folder packing cancelled.");

    if (processedCount < totalFiles && performance.now() - lastYield >= 12) {
      await yieldToEventLoop();
      lastYield = performance.now();
    }
  }

  throwIfAborted(signal, "Folder packing cancelled.");
  zipStream.end();

  if (streamError) {
    throw new FolderUploadError(
      `Failed to create ZIP archive: ${(streamError as Error).message}`,
      "upload_failed"
    );
  }

  if (includedCount === 0) {
    throw new FolderUploadError(
      "Could not read any deployable files from the selected folder.",
      "empty"
    );
  }

  const zipBlob = new Blob(zipChunks, { type: "application/zip" });
  if (zipBlob.size > MAX_UPLOAD_COMPRESSED_BYTES) {
    const hint = buildSizeOffenderHint(dirBytes, largestFile);
    throw new FolderUploadError(
      `Archive is ${formatBytes(zipBlob.size)}, exceeding the ${formatBytes(MAX_UPLOAD_COMPRESSED_BYTES)} upload limit.${hint} Exclude heavy folders in .gitignore.`,
      "too_large_compressed"
    );
  }

  return {
    zipBlob,
    projectName: selection.projectName,
    includedCount,
    skippedCount: selection.skippedCount + (skippedUnreadableCount - (selection.skippedUnreadableCount ?? 0)),
    skippedUnreadableCount,
    skippedDirs: selection.skippedDirs,
    skippedEnvFiles: selection.skippedEnvFiles,
    uncompressedBytes,
    compressedBytes: zipBlob.size,
    usedStoreOnly: useStoreOnly,
  };
}

export async function uploadProjectArchive<T = SandboxSession>(params: {
  archive: Blob;
  projectName: string;
  overrides?: SessionOverrides | null;
  onProgress?: (percent: number) => void;
  signal?: AbortSignal;
  endpoint?: string;
}): Promise<T> {
  const { archive, projectName, overrides, onProgress, signal, endpoint } = params;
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
  const normalizedEndpoint = endpoint
    ? endpoint.startsWith("http")
      ? endpoint
      : `${getApiHttpBase()}${endpoint.startsWith("/") ? endpoint : `/${endpoint}`}`
    : `${getApiHttpBase()}/api/sessions/upload`;
  const targetUrl = normalizedEndpoint;

  if (typeof XMLHttpRequest !== "undefined") {
    return await new Promise<T>((resolve, reject) => {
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
          resolve((parsed ?? {}) as T);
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
  return (parsed ?? {}) as T;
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
