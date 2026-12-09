import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

function parseArgs(argv) {
  const out = { dir: "/app", cmd: "", altDir: "", altCmd: "", strict: false };
  for (let i = 0; i < argv.length; i += 1) {
    const k = argv[i];
    const v = argv[i + 1] ?? "";
    if (k === "--dir") {
      out.dir = v;
      i += 1;
    } else if (k === "--cmd") {
      out.cmd = v;
      i += 1;
    } else if (k === "--alt-dir") {
      out.altDir = v;
      i += 1;
    } else if (k === "--alt-cmd") {
      out.altCmd = v;
      i += 1;
    } else if (k === "--strict") {
      out.strict = true;
    }
  }
  return out;
}

function buildEnv() {
  const env = { ...process.env };
  const opts = String(env.NODE_OPTIONS || "");
  if (!opts.includes("--max-old-space-size")) {
    env.NODE_OPTIONS = `${opts} --max-old-space-size=1536`.trim();
  }
  return env;
}

function runCmd(cwd, cmd, env) {
  if (!cmd) return 1;
  const res = spawnSync(cmd, { cwd, shell: "/bin/sh", stdio: "inherit", env });
  return typeof res.status === "number" ? res.status : 1;
}

function cleanPartialBuild(nodeDir) {
  const nextDir = path.join(nodeDir, ".next");
  if (fs.existsSync(nextDir)) {
    for (const entry of fs.readdirSync(nextDir)) {
      if (entry === "cache") continue;
      fs.rmSync(path.join(nextDir, entry), { recursive: true, force: true });
    }
  }
  const distDir = path.join(nodeDir, "dist");
  if (fs.existsSync(distDir)) {
    fs.rmSync(distDir, { recursive: true, force: true });
  }
}

function isNextProject(nodeDir) {
  const configs = [
    "next.config.ts",
    "next.config.mts",
    "next.config.mjs",
    "next.config.js",
    "next.config.cjs",
  ];
  if (configs.some((f) => fs.existsSync(path.join(nodeDir, f)))) {
    return true;
  }
  const pkgPath = path.join(nodeDir, "package.json");
  if (!fs.existsSync(pkgPath)) return false;
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf8"));
    return Boolean(pkg?.dependencies?.next || pkg?.devDependencies?.next);
  } catch {
    return false;
  }
}

function nextMajorVersion(nodeDir) {
  const pkgPath = path.join(nodeDir, "node_modules", "next", "package.json");
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf8"));
    const m = String(pkg?.version || "").match(/^(\d+)/);
    return m ? Number(m[1]) : 16;
  } catch {
    return 16;
  }
}

function buildWrapperCode({ ext, backupName, includeEslint, pkgIsEsm, origText }) {
  const patchExpr = includeEslint
    ? `{ ...(cfg || {}), typescript: { ...((cfg && cfg.typescript) || {}), ignoreBuildErrors: true }, eslint: { ...((cfg && cfg.eslint) || {}), ignoreDuringBuilds: true } }`
    : `{ ...(cfg || {}), typescript: { ...((cfg && cfg.typescript) || {}), ignoreBuildErrors: true } }`;

  if (ext === ".ts" || ext === ".mts") {
    const importBase = `./${backupName.replace(/\.(ts|mts)$/, "")}`;
    return [
      "// @ts-nocheck",
      `import orig from "${importBase}";`,
      `const wrap = (cfg: any) => (${patchExpr});`,
      `export default typeof orig === "function" ? async (...args: any[]) => wrap(await orig(...args)) : wrap(orig);`,
      "",
    ].join("\n");
  }

  const looksEsm =
    ext === ".mjs" || (ext === ".js" && (pkgIsEsm || /\bexport\s+default\b/.test(origText)));
  if (looksEsm) {
    return [
      `import orig from "./${backupName}";`,
      `const wrap = (cfg) => (${patchExpr});`,
      `export default typeof orig === "function" ? async (...args) => wrap(await orig(...args)) : wrap(orig);`,
      "",
    ].join("\n");
  }

  return [
    `const orig = require("./${backupName}");`,
    `const resolved = orig && orig.__esModule ? orig.default : orig;`,
    `const wrap = (cfg) => (${patchExpr});`,
    `module.exports = typeof resolved === "function" ? async (...args) => wrap(await resolved(...args)) : wrap(resolved);`,
    "",
  ].join("\n");
}

function retryNextWithoutTypecheck(nodeDir, cmd, env) {
  cleanPartialBuild(nodeDir);
  const candidates = [
    "next.config.ts",
    "next.config.mts",
    "next.config.mjs",
    "next.config.js",
    "next.config.cjs",
  ];
  const existing = candidates.find((name) => fs.existsSync(path.join(nodeDir, name))) || null;
  const includeEslint = nextMajorVersion(nodeDir) < 16;

  let pkgIsEsm = false;
  try {
    const pkg = JSON.parse(fs.readFileSync(path.join(nodeDir, "package.json"), "utf8"));
    pkgIsEsm = pkg?.type === "module";
  } catch {
    pkgIsEsm = false;
  }

  if (existing) {
    const ext = path.extname(existing);
    const origPath = path.join(nodeDir, existing);
    const backupName = `next.config.branchbox_orig${ext}`;
    const backupPath = path.join(nodeDir, backupName);
    const origText = fs.readFileSync(origPath, "utf8");
    fs.renameSync(origPath, backupPath);
    try {
      const wrapper = buildWrapperCode({ ext, backupName, includeEslint, pkgIsEsm, origText });
      fs.writeFileSync(origPath, wrapper, "utf8");
      console.log(
        `[branchbox] Primary Next.js build failed; retrying production build with typescript.ignoreBuildErrors=true`
      );
      const rc = runCmd(nodeDir, cmd, env);
      return rc === 0 && fs.existsSync(path.join(nodeDir, ".next", "BUILD_ID"));
    } finally {
      fs.rmSync(origPath, { force: true });
      if (fs.existsSync(backupPath)) {
        fs.renameSync(backupPath, origPath);
      }
    }
  }

  const tempPath = path.join(nodeDir, "next.config.mjs");
  const patchObj = includeEslint
    ? `{ typescript: { ignoreBuildErrors: true }, eslint: { ignoreDuringBuilds: true } }`
    : `{ typescript: { ignoreBuildErrors: true } }`;
  fs.writeFileSync(tempPath, `export default ${patchObj};\n`, "utf8");
  try {
    console.log(
      `[branchbox] Primary Next.js build failed; retrying production build with typescript.ignoreBuildErrors=true`
    );
    const rc = runCmd(nodeDir, cmd, env);
    return rc === 0 && fs.existsSync(path.join(nodeDir, ".next", "BUILD_ID"));
  } finally {
    fs.rmSync(tempPath, { force: true });
  }
}

const args = parseArgs(process.argv.slice(2));
const env = buildEnv();

let ok = false;
if (args.altDir && args.altCmd) {
  ok = runCmd(args.altDir, args.altCmd, env) === 0;
  if (!ok && args.dir !== args.altDir && args.cmd) {
    ok = runCmd(args.dir, args.cmd, env) === 0;
  }
} else if (args.cmd) {
  ok = runCmd(args.dir, args.cmd, env) === 0;
}

if (!ok && !args.strict && isNextProject(args.dir) && args.cmd) {
  ok = retryNextWithoutTypecheck(args.dir, args.cmd, env);
  if (ok) {
    console.log("[branchbox] Next.js production fallback build succeeded (.next/BUILD_ID ready)");
  }
}

if (!ok) {
  cleanPartialBuild(args.dir);
  if (args.strict) {
    console.error("[branchbox] ERROR: strict production frontend build failed");
    process.exit(1);
  }
  console.log("[branchbox] WARN: frontend build failed; falling back to dev/runtime server");
}

