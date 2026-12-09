import { unzipSync } from "fflate";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setCsrfToken } from "../lib/auth-client";
import {
  CollectedFolderSelection,
  FileSystemDirectoryEntryLike,
  FileSystemEntryLike,
  FileSystemFileEntryLike,
  FolderUploadError,
  MAX_UPLOAD_COMPRESSED_BYTES,
  MAX_UPLOAD_FILES,
  MAX_UPLOAD_UNCOMPRESSED_BYTES,
  PER_FILE_READ_TIMEOUT_MS,
  STORE_ONLY_SOURCE_THRESHOLD_BYTES,
  collectDroppedEntries,
  collectFileListEntries,
  packFolderToZip,
  uploadProjectArchive,
} from "../lib/folder-upload";

type MockTreeNode =
  | { kind: "file"; name: string; content: string | Uint8Array; onRead?: () => void }
  | { kind: "dir"; name: string; children: MockTreeNode[]; batchSize?: number };

function buildMockEntry(node: MockTreeNode): FileSystemEntryLike {
  if (node.kind === "file") {
    const raw =
      typeof node.content === "string"
        ? new TextEncoder().encode(node.content)
        : node.content;
    const f = new File([raw.slice() as Uint8Array<ArrayBuffer>], node.name);
    const entry: FileSystemFileEntryLike = {
      isFile: true,
      isDirectory: false,
      name: node.name,
      file(resolve) {
        node.onRead?.();
        resolve(f);
      },
    };
    return entry;
  }

  const childEntries = node.children.map((c) => buildMockEntry(c));
  const batchSize = node.batchSize ?? 100;
  const dirEntry: FileSystemDirectoryEntryLike = {
    isFile: false,
    isDirectory: true,
    name: node.name,
    createReader() {
      let cursor = 0;
      return {
        readEntries(resolve) {
          if (cursor >= childEntries.length) {
            resolve([]);
            return;
          }
          const slice = childEntries.slice(cursor, cursor + batchSize);
          cursor += slice.length;
          resolve(slice);
        },
      };
    },
  };
  return dirEntry;
}

function makeDropPayload(entries: FileSystemEntryLike[], files: File[] = []): Pick<DataTransfer, "items" | "files"> {
  const items = entries.map((entry) => ({
    kind: "file",
    webkitGetAsEntry: () => entry,
  })) as unknown as DataTransferItemList;
  const fileList = files as unknown as FileList;
  return { items, files: fileList };
}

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

describe("Phase 3 client-side folder traversal, filtering, and fflate packer", () => {
  it("excludes node_modules, .git, .next, __pycache__, and .env secrets while keeping code and .env.example", async () => {
    const heavyNodeModuleSpy = vi.fn();
    const secretEnvSpy = vi.fn();

    const tree: MockTreeNode = {
      kind: "dir",
      name: "my-next-app",
      children: [
        { kind: "file", name: "package.json", content: '{"name":"my-next-app","scripts":{"dev":"next dev"}}' },
        { kind: "file", name: "package-lock.json", content: '{"lockfileVersion":3}' },
        { kind: "file", name: ".env", content: "DB_PASSWORD=topsecret", onRead: secretEnvSpy },
        { kind: "file", name: ".env.local", content: "API_KEY=secret", onRead: secretEnvSpy },
        { kind: "file", name: ".env.production.local", content: "PROD=secret", onRead: secretEnvSpy },
        { kind: "file", name: ".env.example", content: "DATABASE_URL=postgres://localhost/app\n" },
        { kind: "file", name: ".DS_Store", content: "macnoise" },
        { kind: "file", name: "debug.log", content: "log line" },
        {
          kind: "dir",
          name: "src",
          children: [
            { kind: "file", name: "index.ts", content: "export const ok = true;\n" },
            { kind: "file", name: "logo.png", content: new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]) },
          ],
        },
        {
          kind: "dir",
          name: "node_modules",
          children: [{ kind: "file", name: "huge.js", content: "x".repeat(1000), onRead: heavyNodeModuleSpy }],
        },
        {
          kind: "dir",
          name: ".git",
          children: [{ kind: "file", name: "HEAD", content: "ref: refs/heads/main\n" }],
        },
        {
          kind: "dir",
          name: ".next",
          children: [{ kind: "file", name: "BUILD_ID", content: "build123" }],
        },
        {
          kind: "dir",
          name: "__pycache__",
          children: [{ kind: "file", name: "app.cpython-312.pyc", content: "bytecode" }],
        },
      ],
    };

    const selection = await collectDroppedEntries(makeDropPayload([buildMockEntry(tree)]));
    expect(selection.kind).toBe("folder");
    const folder = selection as CollectedFolderSelection;

    // Never reads bytes or File handles inside skipped excluded directories/files
    expect(heavyNodeModuleSpy).not.toHaveBeenCalled();
    expect(secretEnvSpy).not.toHaveBeenCalled();

    const relPaths = folder.entries.map((e) => e.relativePath).sort();
    expect(relPaths).toEqual([
      ".env.example",
      "package-lock.json",
      "package.json",
      "src/index.ts",
      "src/logo.png",
    ]);
    expect(folder.projectName).toBe("my-next-app");
    expect(folder.skippedEnvFiles.sort()).toEqual([".env", ".env.local", ".env.production.local"]);
    expect(folder.skippedDirs).toEqual(expect.arrayContaining(["node_modules", ".git", ".next", "__pycache__"]));

    // Never creates Web Workers or blob: worker URLs
    const workerSpy = vi.fn(() => {
      throw new Error("Web Workers must never be spawned during ZIP packing");
    });
    vi.stubGlobal("Worker", workerSpy);
    const createObjectUrlSpy = vi.spyOn(URL, "createObjectURL");

    const progressUpdates: Array<[number, number]> = [];
    const packed = await packFolderToZip(folder, {
      onPackProgress: (done, total) => progressUpdates.push([done, total]),
    });
    expect(workerSpy).not.toHaveBeenCalled();
    expect(createObjectUrlSpy).not.toHaveBeenCalled();
    expect(packed.usedStoreOnly).toBe(true);
    expect(packed.includedCount).toBe(5);
    expect(packed.projectName).toBe("my-next-app");
    expect(packed.compressedBytes).toBeGreaterThan(0);
    expect(progressUpdates.length).toBeGreaterThanOrEqual(1);
    expect(progressUpdates[progressUpdates.length - 1]).toEqual([5, 5]);

    // Check ZIP magic bytes PK\x03\x04 and unzip normalized contents
    const zipBytes = new Uint8Array(await packed.zipBlob.arrayBuffer());
    expect(Array.from(zipBytes.slice(0, 4))).toEqual([0x50, 0x4b, 0x03, 0x04]);

    const extracted = unzipSync(zipBytes);
    expect(Object.keys(extracted).sort()).toEqual([
      ".env.example",
      "package-lock.json",
      "package.json",
      "src/index.ts",
      "src/logo.png",
    ]);
    expect(new TextDecoder().decode(extracted["src/index.ts"])).toBe("export const ok = true;\n");
  });

  it("applies root .gitignore rules before packing while supporting negations", async () => {
    const ignoredArtifactSpy = vi.fn();
    const files = [
      makeWebkitFile("web-app/.gitignore", "*.generated.ts\nartifacts/\n!artifacts/keep.txt\n/secret-root.txt\n"),
      makeWebkitFile("web-app/package.json", '{"name":"web-app"}'),
      makeWebkitFile("web-app/src/api.generated.ts", "// generated"),
      makeWebkitFile("web-app/artifacts/temp.bin", "temp"),
      makeWebkitFile("web-app/artifacts/keep.txt", "keep me"),
      makeWebkitFile("web-app/secret-root.txt", "skip root only"),
      makeWebkitFile("web-app/docs/secret-root.txt", "keep nested"),
      makeWebkitFile("web-app/.env", "SECRET=nope"),
    ];
    // Verify we don't even read bytes of ignored files inside webkitdirectory
    Object.defineProperty(files[2], "arrayBuffer", {
      value: () => {
        ignoredArtifactSpy();
        return Promise.resolve(new ArrayBuffer(0));
      },
    });

    const selection = (await collectFileListEntries(files)) as CollectedFolderSelection;
    const rels = selection.entries.map((e) => e.relativePath).sort();
    expect(rels).toEqual([
      ".gitignore",
      "artifacts/keep.txt",
      "docs/secret-root.txt",
      "package.json",
    ]);
    expect(selection.skippedEnvFiles).toEqual([".env"]);

    await packFolderToZip(selection);
    expect(ignoredArtifactSpy).not.toHaveBeenCalled();
  });

  it("collects all entries when FileSystemDirectoryReader returns >100 items in multiple batches", async () => {
    const fileNodes: MockTreeNode[] = Array.from({ length: 235 }, (_, idx) => ({
      kind: "file" as const,
      name: `file-${String(idx).padStart(3, "0")}.txt`,
      content: `hello ${idx}`,
    }));
    const tree: MockTreeNode = {
      kind: "dir",
      name: "many-files-app",
      batchSize: 60, // forces 4 batches (60, 60, 60, 55, [])
      children: fileNodes,
    };

    const selection = (await collectDroppedEntries(makeDropPayload([buildMockEntry(tree)]))) as CollectedFolderSelection;
    expect(selection.kind).toBe("folder");
    expect(selection.entries).toHaveLength(235);
    expect(selection.entries[0].relativePath).toBe("file-000.txt");
    expect(selection.entries[234].relativePath).toBe("file-234.txt");
  });

  it("passes through single .zip drop directly and rejects oversized zips, oversized byte caps, and >5000 files", async () => {
    const zipBytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 1, 2, 3, 4]);
    const zipFile = new File([zipBytes], "local-service.zip", { type: "application/zip" });
    const zipEntry: FileSystemFileEntryLike = {
      isFile: true,
      isDirectory: false,
      name: "local-service.zip",
      file: (resolve) => resolve(zipFile),
    };

    const direct = await collectDroppedEntries(makeDropPayload([zipEntry]));
    expect(direct.kind).toBe("zip");
    if (direct.kind === "zip") {
      expect(direct.projectName).toBe("local-service");
      expect(direct.zipFile).toBe(zipFile);
      expect(direct.compressedBytes).toBe(zipBytes.byteLength);
    }

    // Oversized ZIP rejected fast
    const oversizedZip = new File([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], "huge.zip");
    Object.defineProperty(oversizedZip, "size", { value: MAX_UPLOAD_COMPRESSED_BYTES + 1 });
    await expect(collectFileListEntries([oversizedZip])).rejects.toThrow(FolderUploadError);

    // > 5000 files rejected fast before reading file buffers
    const tooManyEntries: CollectedFolderSelection = {
      kind: "folder",
      projectName: "huge-repo",
      entries: Array.from({ length: MAX_UPLOAD_FILES + 1 }, (_, i) => ({
        relativePath: `f-${i}.txt`,
        file: new File(["a"], `f-${i}.txt`),
      })),
      skippedCount: 0,
      skippedUnreadableCount: 0,
      skippedDirs: [],
      skippedEnvFiles: [],
      totalScannedBytes: MAX_UPLOAD_FILES + 1,
    };
    await expect(packFolderToZip(tooManyEntries)).rejects.toMatchObject({
      code: "too_many_files",
    });

    // > 200 MB uncompressed rejected fast before reading further files
    const hugeVirtualFile = new File(["x"], "dataset.bin");
    Object.defineProperty(hugeVirtualFile, "size", {
      value: MAX_UPLOAD_UNCOMPRESSED_BYTES + 1,
    });
    const tooLargeUncompressed: CollectedFolderSelection = {
      kind: "folder",
      projectName: "big-assets",
      entries: [{ relativePath: "assets/dataset.bin", file: hugeVirtualFile }],
      skippedCount: 0,
      skippedUnreadableCount: 0,
      skippedDirs: [],
      skippedEnvFiles: [],
      totalScannedBytes: MAX_UPLOAD_UNCOMPRESSED_BYTES + 1,
    };
    await expect(packFolderToZip(tooLargeUncompressed)).rejects.toThrow(/largest folder 'assets'/i);
  });

  it("collects multi-batch >100 entry drops (365 files) and loose multi-file drops and packs without Web Workers", async () => {
    const workerSpy = vi.fn(() => {
      throw new Error("Web Worker must not be used");
    });
    vi.stubGlobal("Worker", workerSpy);
    const createObjectUrlSpy = vi.spyOn(URL, "createObjectURL");

    const fileNodes: MockTreeNode[] = Array.from({ length: 365 }, (_, idx) => ({
      kind: "file" as const,
      name: `file-${String(idx).padStart(3, "0")}.txt`,
      content: `hello ${idx}`,
    }));
    const tree: MockTreeNode = {
      kind: "dir",
      name: "many-files-app",
      batchSize: 95,
      children: fileNodes,
    };

    const selection = (await collectDroppedEntries(makeDropPayload([buildMockEntry(tree)]))) as CollectedFolderSelection;
    expect(selection.entries).toHaveLength(365);

    const progressMarks: Array<[number, number]> = [];
    const packed = await packFolderToZip(selection, {
      onPackProgress: (done, total) => progressMarks.push([done, total]),
    });
    expect(workerSpy).not.toHaveBeenCalled();
    expect(createObjectUrlSpy).not.toHaveBeenCalled();
    expect(packed.usedStoreOnly).toBe(true);
    expect(packed.includedCount).toBe(365);
    expect(progressMarks.length).toBeGreaterThan(10);
    expect(progressMarks[progressMarks.length - 1]).toEqual([365, 365]);

    const unzipped = unzipSync(new Uint8Array(await packed.zipBlob.arrayBuffer()));
    expect(Object.keys(unzipped)).toHaveLength(365);

    // Loose multi-file drop works cleanly
    const looseNodes: FileSystemEntryLike[] = [
      buildMockEntry({ kind: "file", name: "package.json", content: '{"name":"loose"}' }),
      buildMockEntry({ kind: "file", name: "index.js", content: "console.log(1);" }),
      buildMockEntry({ kind: "dir", name: "lib", children: [{ kind: "file", name: "util.js", content: "export {};" }] }),
    ];
    const loose = (await collectDroppedEntries(makeDropPayload(looseNodes))) as CollectedFolderSelection;
    expect(loose.entries.map((e) => e.relativePath).sort()).toEqual([
      "index.js",
      "lib/util.js",
      "package.json",
    ]);
  });

  it("uses fast deflate (> 25 MB source) for text while passing precompressed assets through", async () => {
    const chunk1MB = "a".repeat(1024 * 1024);
    const largeEntries: CollectedFolderSelection["entries"] = [];
    for (let i = 0; i < 26; i += 1) {
      largeEntries.push({
        relativePath: `src/data-${String(i).padStart(2, "0")}.txt`,
        file: new File([chunk1MB], `data-${i}.txt`),
      });
    }
    const fakePng = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 99, 100]);
    largeEntries.push({
      relativePath: "public/logo.png",
      file: new File([fakePng], "logo.png"),
    });

    const packed = await packFolderToZip({
      kind: "folder",
      projectName: "large-text-proj",
      entries: largeEntries,
      skippedCount: 0,
      skippedUnreadableCount: 0,
      skippedDirs: [],
      skippedEnvFiles: [],
      totalScannedBytes: STORE_ONLY_SOURCE_THRESHOLD_BYTES + 1024 * 1024,
    });

    expect(packed.usedStoreOnly).toBe(false);
    expect(packed.uncompressedBytes).toBe(26 * 1024 * 1024 + fakePng.byteLength);
    expect(packed.compressedBytes).toBeLessThan(500 * 1024);

    const extracted = unzipSync(new Uint8Array(await packed.zipBlob.arrayBuffer()));
    expect(Object.keys(extracted)).toHaveLength(27);
    expect(Array.from(extracted["public/logo.png"])).toEqual(Array.from(fakePng));
  });

  it("skips broken/hanging file reads without deadlocking and supports mid-pack AbortSignal cancel", async () => {
    // 1. Failing & hanging entry during scan and during pack
    const brokenEntry: FileSystemFileEntryLike = {
      isFile: true,
      isDirectory: false,
      name: "broken-symlink.txt",
      file: (_res, rej) => rej?.(new Error("EIO: broken symlink")),
    };
    const validEntry = buildMockEntry({
      kind: "file",
      name: "app.py",
      content: "print('ok')\n",
    });
    const rootEntry: FileSystemDirectoryEntryLike = {
      isFile: false,
      isDirectory: true,
      name: "py-proj",
      createReader() {
        let called = false;
        return {
          readEntries(resolve) {
            if (called) {
              resolve([]);
              return;
            }
            called = true;
            resolve([brokenEntry, validEntry]);
          },
        };
      },
    };

    const collected = (await collectDroppedEntries(makeDropPayload([rootEntry]))) as CollectedFolderSelection;
    expect(collected.skippedUnreadableCount).toBe(1);
    expect(collected.entries.map((e) => e.relativePath)).toEqual(["app.py"]);

    // Hanging arrayBuffer read skips after PER_FILE_READ_TIMEOUT_MS without hanging
    vi.useFakeTimers();
    const hangingFile = new File(["never"], "hang.txt");
    Object.defineProperty(hangingFile, "arrayBuffer", {
      value: () => new Promise<ArrayBuffer>(() => {}),
    });
    const packPromise = packFolderToZip({
      kind: "folder",
      projectName: "mixed-proj",
      entries: [
        { relativePath: "hang.txt", file: hangingFile },
        { relativePath: "good.txt", file: new File(["ok"], "good.txt") },
      ],
      skippedCount: 0,
      skippedUnreadableCount: 0,
      skippedDirs: [],
      skippedEnvFiles: [],
      totalScannedBytes: 7,
    });
    await vi.advanceTimersByTimeAsync(PER_FILE_READ_TIMEOUT_MS + 100);
    const packed = await packPromise;
    vi.useRealTimers();

    expect(packed.includedCount).toBe(1);
    expect(packed.skippedUnreadableCount).toBe(1);
    const extracted = unzipSync(new Uint8Array(await packed.zipBlob.arrayBuffer()));
    expect(Object.keys(extracted)).toEqual(["good.txt"]);

    // 2. Mid-pack AbortSignal cancels cleanly
    const abortCtrl = new AbortController();
    const many = Array.from({ length: 24 }, (_, idx) => ({
      relativePath: `f-${idx}.txt`,
      file: new File([`content-${idx}`], `f-${idx}.txt`),
    }));
    await expect(
      packFolderToZip(
        {
          kind: "folder",
          projectName: "cancel-proj",
          entries: many,
          skippedCount: 0,
          skippedUnreadableCount: 0,
          skippedDirs: [],
          skippedEnvFiles: [],
          totalScannedBytes: 240,
        },
        {
          signal: abortCtrl.signal,
          onPackProgress: (done) => {
            if (done >= 8) abortCtrl.abort();
          },
        }
      )
    ).rejects.toMatchObject({ code: "aborted" });
  });

  it("uploads archive with FormData, CSRF header, real progress events, and cancel support", async () => {
    setCsrfToken("csrf-test-token");
    const sentForms: FormData[] = [];
    const reqHeaders: Record<string, string> = {};
    let triggerAbort!: () => void;

    class MockXHR {
      withCredentials = false;
      status = 201;
      responseText = JSON.stringify({
        session_id: "up-sess-1",
        source_type: "upload",
        project_name: "my-app",
      });
      upload: { onprogress?: (ev: { lengthComputable: boolean; loaded: number; total: number }) => void } = {};
      onload?: () => void;
      onerror?: () => void;
      onabort?: () => void;

      open() {}
      setRequestHeader(k: string, v: string) {
        reqHeaders[k] = v;
      }
      abort() {
        this.onabort?.();
      }
      send(body: FormData) {
        sentForms.push(body);
        triggerAbort = () => this.onabort?.();
        queueMicrotask(() => {
          this.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 });
          this.onload?.();
        });
      }
    }

    vi.stubGlobal("XMLHttpRequest", MockXHR);

    const progressMarks: number[] = [];
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0, 0])], {
      type: "application/zip",
    });
    const session = await uploadProjectArchive({
      archive: blob,
      projectName: "My App",
      overrides: { preview_mode: "fast", port: 4000 },
      onProgress: (pct) => progressMarks.push(pct),
    });

    expect(session.session_id).toBe("up-sess-1");
    expect(reqHeaders["X-CSRF-Token"]).toBe("csrf-test-token");
    expect(progressMarks).toEqual([50, 100]);
    expect(sentForms[0].get("project_name")).toBe("My App");
    expect(sentForms[0].get("overrides_json")).toBe(JSON.stringify({ preview_mode: "fast", port: 4000 }));
    expect(sentForms[0].get("archive")).toBeTruthy();

    // Verify AbortController cancellation rejects cleanly
    class HangingMockXHR extends MockXHR {
      override send() {
        triggerAbort = () => this.onabort?.();
      }
    }
    vi.stubGlobal("XMLHttpRequest", HangingMockXHR);
    const ac = new AbortController();
    const pending = uploadProjectArchive({
      archive: blob,
      projectName: "Cancel App",
      signal: ac.signal,
    });
    await Promise.resolve();
    ac.abort();
    await expect(pending).rejects.toMatchObject({ code: "aborted" });
    expect(typeof triggerAbort).toBe("function");
  });
});
