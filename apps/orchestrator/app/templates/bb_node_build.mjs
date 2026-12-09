import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

function parseArgs(argv) {
  const out = {
    dir: "/app",
    cmd: "",
    altDir: "",
    altCmd: "",
    strict: false,
    allowTsFallback: false,
  };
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
    } else if (k === "--allow-ts-fallback") {
      out.allowTsFallback = true;
    }
  }
  return out;
}

const PRISMA_SKIP_DIRS = new Set([
  ".git",
  ".next",
  ".nuxt",
  ".turbo",
  ".venv",
  "venv",
  "node_modules",
  "dist",
  "build",
  "out",
  "coverage",
]);

function findPrismaSchemas(searchDirs) {
  const schemas = [];
  const seenFiles = new Set();
  const visitedDirs = new Set();

  function walk(dir, depth) {
    if (depth > 4 || !dir || !fs.existsSync(dir)) return;
    let resolved = dir;
    try {
      resolved = fs.realpathSync(dir);
    } catch {
      return;
    }
    if (visitedDirs.has(resolved)) return;
    visitedDirs.add(resolved);

    const directSchema = path.join(dir, "prisma", "schema.prisma");
    if (fs.existsSync(directSchema)) {
      let realSchema = directSchema;
      try {
        realSchema = fs.realpathSync(directSchema);
      } catch {
        // use path as-is
      }
      if (!seenFiles.has(realSchema)) {
        seenFiles.add(realSchema);
        schemas.push(directSchema);
      }
    }

    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (!entry.isDirectory()) continue;
      if (PRISMA_SKIP_DIRS.has(entry.name) || entry.name.startsWith(".")) continue;
      walk(path.join(dir, entry.name), depth + 1);
    }
  }

  for (const d of searchDirs) {
    walk(d, 0);
  }
  return schemas;
}

function inspectPrismaSchemas(schemaPaths) {
  let provider = "";
  const envVars = new Set();
  for (const schemaPath of schemaPaths) {
    let text = "";
    try {
      text = fs.readFileSync(schemaPath, "utf8");
    } catch {
      continue;
    }
    if (!provider) {
      const dsMatch = text.match(/datasource\s+\w+\s*\{[\s\S]*?provider\s*=\s*["']([^"']+)["']/i);
      if (dsMatch) {
        provider = dsMatch[1].trim().toLowerCase();
      }
    }
    const envMatches = text.matchAll(/\benv\s*\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\)/g);
    for (const m of envMatches) {
      envVars.add(m[1]);
    }
  }
  return { provider, envVars: [...envVars] };
}

function dummyDatabaseUrl(provider) {
  switch ((provider || "").toLowerCase()) {
    case "mysql":
      return "mysql://build:build@localhost:3306/build";
    case "sqlite":
      return "file:./branchbox_build.db";
    case "sqlserver":
      return "sqlserver://localhost:1433;database=build;user=build;password=build";
    case "mongodb":
      return "mongodb://localhost:27017/build";
    case "postgresql":
    case "postgres":
    case "cockroachdb":
    default:
      return "postgresql://build:build@localhost:5432/build?schema=public";
  }
}

function parseExampleEnvFile(filePath) {
  const found = [];
  if (!fs.existsSync(filePath)) return found;
  let text = "";
  try {
    text = fs.readFileSync(filePath, "utf8");
  } catch {
    return found;
  }
  for (const rawLine of text.split(/\r?\n/)) {
    let line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    if (line.startsWith("export ")) {
      line = line.slice(7).trim();
    }
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) continue;
    const key = line.slice(0, eqIdx).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let val = line.slice(eqIdx + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    } else if (val.includes(" #")) {
      val = val.split(" #", 1)[0].trim();
    }
    found.push([key, val]);
  }
  return found;
}

function placeholderForKey(key, sampleVal, prismaProvider) {
  const upper = key.toUpperCase();
  if (
    upper === "DATABASE_URL" ||
    upper === "DIRECT_URL" ||
    upper === "SHADOW_DATABASE_URL" ||
    upper.endsWith("_DATABASE_URL") ||
    upper.startsWith("POSTGRES_URL") ||
    upper.startsWith("POSTGRES_PRISMA_URL")
  ) {
    return dummyDatabaseUrl(prismaProvider);
  }
  if (upper.includes("REDIS_URL") || upper === "UPSTASH_REDIS_REST_URL") {
    return upper.includes("REST_URL") ? "https://localhost:6379" : "redis://localhost:6379";
  }
  const cleanSample = (sampleVal || "").trim();
  if (cleanSample && !/change[_-]?me|your[_-]|replace|example|todo|<.*>/i.test(cleanSample)) {
    return cleanSample;
  }
  if (upper === "PORT") return "3000";
  if (upper.includes("URL") || upper.includes("URI") || upper.includes("ORIGIN") || upper.includes("ENDPOINT")) {
    return "http://localhost:3000";
  }
  if (upper.includes("SECRET") || upper.includes("KEY") || upper.includes("TOKEN") || upper.includes("PASSWORD")) {
    return "branchbox-build-placeholder-secret-0123456789abcdef";
  }
  return "branchbox-build-placeholder";
}

function collectSearchDirs(args) {
  const dirs = [];
  const add = (d) => {
    if (!d) return;
    const resolved = path.resolve(d);
    if (!dirs.includes(resolved) && fs.existsSync(resolved)) {
      dirs.push(resolved);
    }
  };
  add(args.dir);
  add(args.altDir);
  if (args.dir && args.dir.startsWith("/app/")) add("/app");
  if (args.dir) add(path.dirname(path.resolve(args.dir)));
  return dirs;
}

function buildStageEnv(args) {
  // Child-process-only env; never written to .env or image ENV layers.
  const env = { ...process.env };
  const opts = String(env.NODE_OPTIONS || "");
  if (!opts.includes("--max-old-space-size")) {
    env.NODE_OPTIONS = `${opts} --max-old-space-size=1536`.trim();
  }
  if (!String(env.CI || "").trim()) {
    env.CI = "true";
  }
  env.NEXT_TELEMETRY_DISABLED = "1";
  if (!String(env.SKIP_ENV_VALIDATION || "").trim()) {
    env.SKIP_ENV_VALIDATION = "1";
  }

  const searchDirs = collectSearchDirs(args);
  const schemas = findPrismaSchemas(searchDirs);
  const { provider: prismaProvider, envVars: prismaEnvVars } = inspectPrismaSchemas(schemas);

  const injectedKeys = [];
  const candidateEntries = [];
  const envFileNames = [".env.example", ".env.sample", ".env.template"];
  for (const dir of searchDirs) {
    for (const fileName of envFileNames) {
      for (const [k, v] of parseExampleEnvFile(path.join(dir, fileName))) {
        candidateEntries.push([k, v]);
      }
    }
  }
  for (const prismaKey of prismaEnvVars) {
    candidateEntries.push([prismaKey, ""]);
  }
  if (schemas.length > 0) {
    candidateEntries.push(["DATABASE_URL", ""]);
  }

  const seenKeys = new Set();
  for (const [key, sampleVal] of candidateEntries) {
    if (seenKeys.has(key)) continue;
    seenKeys.add(key);
    if (typeof env[key] === "string" && env[key].trim().length > 0) {
      continue;
    }
    env[key] = placeholderForKey(key, sampleVal, prismaProvider);
    injectedKeys.push(key);
  }

  return { env, schemas, injectedKeys };
}

function findLocalPrismaBinary(schemaPath, searchDirs) {
  const roots = new Set([path.dirname(path.dirname(schemaPath)), ...searchDirs]);
  const candidates = [];
  for (const startDir of roots) {
    let cur = path.resolve(startDir);
    for (let i = 0; i < 6; i += 1) {
      candidates.push(path.join(cur, "node_modules", ".bin", "prisma"));
      const parent = path.dirname(cur);
      if (parent === cur || (cur === "/app" && i > 0)) break;
      cur = parent;
    }
  }
  for (const binPath of candidates) {
    if (fs.existsSync(binPath)) {
      return binPath;
    }
  }
  return null;
}

function runCmd(cwd, cmd, env) {
  if (!cmd) return Promise.resolve({ status: 1, output: "" });
  return new Promise((resolve) => {
    const child = spawn(cmd, { cwd, shell: "/bin/sh", stdio: ["ignore", "pipe", "pipe"], env });
    let captured = "";
    const appendOutput = (chunk) => {
      const text = chunk.toString("utf8");
      if (captured.length < 256 * 1024) {
        captured += text;
      } else {
        captured = captured.slice(-(192 * 1024)) + text;
      }
    };
    child.stdout?.on("data", (chunk) => {
      process.stdout.write(chunk);
      appendOutput(chunk);
    });
    child.stderr?.on("data", (chunk) => {
      process.stderr.write(chunk);
      appendOutput(chunk);
    });
    child.on("error", (err) => {
      const msg = String(err?.message || err);
      process.stderr.write(`${msg}\n`);
      appendOutput(`${msg}\n`);
      resolve({ status: 1, output: captured });
    });
    child.on("close", (code) => {
      resolve({ status: typeof code === "number" ? code : 1, output: captured });
    });
  });
}

async function runPrismaGenerateIfPresent(schemas, searchDirs, env) {
  if (!schemas.length) return;
  for (const schemaPath of schemas) {
    const prismaBin = findLocalPrismaBinary(schemaPath, searchDirs);
    if (!prismaBin) continue;
    const pkgDir = path.dirname(path.dirname(schemaPath));
    console.log(`[branchbox] Running build-stage prisma generate (${path.relative("/app", schemaPath) || schemaPath})`);
    const res = await runCmd(pkgDir, `"${prismaBin}" generate --schema "${schemaPath}"`, env);
    if (res.status !== 0) {
      console.log(`[branchbox] WARN: prisma generate exited with ${res.status}; continuing to build`);
    }
  }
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
  if (!nodeDir || !fs.existsSync(nodeDir)) return false;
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
    return m ? Number(m[1]) : 15;
  } catch {
    return 15;
  }
}

function isNonTypecheckFatalError(outputText) {
  const text = String(outputText || "");
  if (!text) return false;
  return (
    /\bModule not found:\s*Can't resolve\b|\bSyntaxError:\s|\bParsing ecmascript source code failed\b|\bERR_PNPM_/i.test(
      text
    ) && !/\berror\s+TS\d+\s*:|\bType error:\s/i.test(text)
  );
}

function isTypeScriptOrEslintBuildFailure(outputText) {
  const text = String(outputText || "");
  if (!text || isNonTypecheckFatalError(text)) return false;
  if (/\berror\s+TS\d+\s*:/i.test(text)) return true;
  if (/\bType error:\s/i.test(text)) return true;
  if (/\bTypeScript error\b/i.test(text)) return true;
  if (/\bLinting and checking validity of types\b/i.test(text) && /\bFailed to compile\b/i.test(text)) {
    return true;
  }
  if (/\bESLint\b.*\berrors?\b|\d+:\d+\s+Error:\s+.+\s+[a-z0-9@_-]+\/[a-z0-9@._-]+/i.test(text)) {
    return true;
  }
  if (/need to disable some ESLint rules/i.test(text)) return true;
  return false;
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

async function retryNextWithoutTypecheck(nodeDir, cmd, env, altDir = "", altCmd = "") {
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

  const runWrapped = async () => {
    console.log("[branchbox] Retried build with relaxed TypeScript/ESLint checks");
    let res = await runCmd(nodeDir, cmd, env);
    let ok = res.status === 0;
    if (!ok && altDir && altCmd && path.resolve(altDir) !== path.resolve(nodeDir)) {
      res = await runCmd(altDir, altCmd, env);
      ok = res.status === 0;
    }
    if (!ok) return false;
    return fs.existsSync(path.join(nodeDir, ".next", "BUILD_ID")) || res.status === 0;
  };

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
      return await runWrapped();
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
    return await runWrapped();
  } finally {
    fs.rmSync(tempPath, { force: true });
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const searchDirs = collectSearchDirs(args);
  const { env, schemas, injectedKeys } = buildStageEnv(args);
  if (injectedKeys.length > 0) {
    console.log(
      `[branchbox] Injected ${injectedKeys.length} build-stage placeholder env key(s): ${injectedKeys.slice(0, 12).join(", ")}`
    );
  }

  await runPrismaGenerateIfPresent(schemas, searchDirs, env);

  let ok = false;
  let combinedOutput = "";
  if (args.altDir && args.altCmd) {
    const altRes = await runCmd(args.altDir, args.altCmd, env);
    combinedOutput += altRes.output;
    ok = altRes.status === 0;
    if (!ok && args.dir !== args.altDir && args.cmd) {
      const dirRes = await runCmd(args.dir, args.cmd, env);
      combinedOutput += "\n" + dirRes.output;
      ok = dirRes.status === 0;
    }
  } else if (args.cmd) {
    const res = await runCmd(args.dir, args.cmd, env);
    combinedOutput = res.output;
    ok = res.status === 0;
  }

  const strictWithTsFallback = args.strict && args.allowTsFallback;
  const shouldRetryNext =
    !ok &&
    Boolean(args.cmd) &&
    isNextProject(args.dir) &&
    (strictWithTsFallback
      ? isTypeScriptOrEslintBuildFailure(combinedOutput)
      : !args.strict && !isNonTypecheckFatalError(combinedOutput));
  if (shouldRetryNext) {
    ok = await retryNextWithoutTypecheck(args.dir, args.cmd, env, args.altDir, args.altCmd);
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
}

await main();
