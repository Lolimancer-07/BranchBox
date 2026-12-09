import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(__dirname, "..");
const srcDir = path.join(webRoot, "node_modules", "monaco-editor", "min", "vs");
const destDir = path.join(webRoot, "public", "monaco", "vs");

if (!fs.existsSync(srcDir)) {
  console.warn("[copy-monaco] monaco-editor/min/vs not found; skipping copy.");
  process.exit(0);
}

fs.mkdirSync(path.dirname(destDir), { recursive: true });
fs.rmSync(destDir, { recursive: true, force: true });
fs.cpSync(srcDir, destDir, { recursive: true });
console.log(`[copy-monaco] Copied Monaco assets -> ${path.relative(webRoot, destDir)}`);
