"""Ordered, deterministic deployment diagnoses. Input must already be redacted."""
from __future__ import annotations

import re

# Specific causes precede generic build failures. No repository content is executed.
RULES = (
    ("prisma_generate", r"@prisma/client did not initialize|prisma.*(?:run|please).*generate|cannot find module ['\"]\.prisma", "Prisma client is missing", "Generate the Prisma client before building.", "Run prisma generate from the directory containing prisma/schema.prisma."),
    ("read_only_filesystem", r"\bEROFS\b|read-only file system", "Filesystem is read only", "The app tried to write outside a writable mount.", "Write project files under /workspace and temporary files under /tmp."),
    ("build_oom", r"heap out of memory|allocation failed|out of memory|exit(?:ed)?(?: with)?(?: code| status)?[ :]+137|oomkilled", "Build ran out of memory", "The process exceeded its memory allowance.", "Reduce build workers or bundle size; keep the Node heap below the container memory limit."),
    ("lockfile_mismatch", r"ERR_PNPM_(?:OUTDATED|BROKEN|FROZEN)_LOCKFILE|npm ci.*(?:in sync|lock)|frozen.lockfile|lockfile.*(?:invalid|out of date)", "Lockfile is out of date", "The manifest and lockfile disagree.", "Regenerate and commit the lockfile with the package manager used by this project."),
    ("missing_env", r"missing (?:required )?(?:env|environment)|environment variable.*(?:not found|not set|required)|Invalid environment variables|MissingSecret", "Environment variable is missing", "A required configuration value is absent.", "Save the required variable in Environment Variables, then retry."),
    ("python_module_missing", r"ModuleNotFoundError|ImportError: No module named", "Python module is missing", "The module is not installed in this environment.", "Add the module to requirements.txt or pyproject.toml and commit the lockfile."),
    ("node_module_missing", r"Cannot find module|Module not found: Can't resolve|ERR_MODULE_NOT_FOUND", "Node module is missing", "An imported package or source path could not be resolved.", "Check dependency declarations, path casing, and workspace package installation."),
    ("typescript_error", r"error TS\d+|Type error:|TypeScript error", "TypeScript check failed", "The compiler found an incompatible type.", "Fix the reported type error and run the build locally."),
    ("eslint_error", r"ESLint.*error|\d+:\d+\s+Error:.*[\w@-]+/[\w.-]+", "Lint check failed", "A configured lint rule rejected the source.", "Fix the reported lint rule or explicitly adjust the project's lint configuration."),
    ("loopback_bind", r"only listening on 127\.0\.0\.1|bound to localhost|must listen on 0\.0\.0\.0", "Server is bound to localhost", "The health probe cannot reach a loopback-only server.", "Bind the server to 0.0.0.0 and use the PORT environment variable."),
    ("port_in_use", r"EADDRINUSE|address already in use", "Port is already in use", "Two processes are trying to listen on the same port.", "Start one web server on PORT or assign distinct ports to secondary services."),
    ("disk_full", r"ENOSPC|no space left on device", "Build disk is full", "BuildKit has insufficient disk space.", "Prune unused build caches and images, then retry."),
    ("permission_denied", r"EACCES|PermissionError|permission denied", "File permission denied", "The process cannot access a required file.", "Check ownership and executable permissions; use writable mount paths for generated files."),
    ("dependency_conflict", r"ERESOLVE|ResolutionImpossible|conflicting dependencies", "Dependency versions conflict", "The dependency resolver could not satisfy all version constraints.", "Align conflicting dependency versions and regenerate the lockfile."),
    ("package_unavailable", r"No matching distribution|could not find a version|ERR_PNPM_NO_MATCHING_VERSION|ETARGET", "Package version is unavailable", "The requested package has no compatible release for this runtime or ARM architecture.", "Choose a supported package version and verify Linux ARM64 wheel availability."),
    ("network_error", r"ENOTFOUND|EAI_AGAIN|ETIMEDOUT|TLS handshake timeout", "Dependency download failed", "A registry or host could not be reached.", "Check registry availability and the build egress allowlist, then retry."),
    ("private_package_auth", r"E401|ERR_PNPM_FETCH_401|401 Unauthorized|authentication required", "Package registry needs credentials", "A private dependency rejected authentication.", "Add the registry token as a build secret and reference it from the package manager configuration."),
    ("node_version", r"EBADENGINE|unsupported engine|requires Node\.js", "Node version is incompatible", "A dependency requires a different Node version.", "Declare a supported Node version in package.json engines or a Dockerfile."),
    ("syntax_error", r"SyntaxError:|Parsing ecmascript source code failed|IndentationError:", "Source syntax is invalid", "The parser could not read a source file.", "Fix the syntax at the reported file and line."),
    ("missing_compiled_binary", r"(?:/app/bin/[^\s:'\"]+[^\n]*(?:no such file or directory|not found|cannot execute|permission denied|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b)|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b[^\n]*(?:/app/bin/|no such file or directory)|/app/bin/[^\s:'\"]+[\s\S]{0,400}exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b[\s\S]{0,400}/app/bin/[^\s:'\"]+)", "Compiled binary is missing", "A native executable under /app/bin failed to compile or was missing at startup (exit status 127).", "Verify compilation succeeds and the repository provides a runnable web server or executable in /app/bin, or configure explicit build_cmd/start_cmd overrides."),
    ("c_library_unsupported", r"C/C\+\+ library or CLI repo detected|no runnable web server found", "Unsupported C/C++ library or CLI repository", "This repository builds a native C/C++ library or CLI tool with no runnable web server.", "Import a web application repository or provide a Dockerfile / .branchbox.yml defining an HTTP service."),
    ("missing_script", r"Missing script:|ERR_PNPM_NO_SCRIPT|Command .* not found", "Build script is missing", "The configured command does not exist.", "Check Root Directory and set an existing build or start script."),
    ("native_compile", r"gyp ERR!|fatal error:.*No such file|unable to execute.*gcc", "Native compilation failed", "A native dependency needs a compiler or system library.", "Install the required toolchain and headers in a Dockerfile, or use a compatible prebuilt package."),
    ("database_connection", r"ECONNREFUSED|PrismaClientInitializationError|could not connect to server", "Service connection failed", "The application cannot connect to its database or backing service.", "Check the connection URL and network access. Avoid querying production data during static generation."),
    ("static_output_missing", r"output directory.*(?:missing|not found)|could not find.*(?:dist|BUILD_ID)|no production build", "Build output is missing", "The expected output directory was not produced.", "Check Build Command and Output Directory relative to Root Directory."),
    ("build_timeout", r"build.*timed out|build.*timeout|deadline exceeded", "Build timed out", "The build did not finish within its time limit.", "Check for interactive commands, hanging downloads, or excessive build parallelism."),
    ("health_timeout", r"health.*(?:timed out|timeout|failed)|not become ready", "Health check failed", "The server did not return a healthy HTTP response.", "Check Start Command, listen on 0.0.0.0:$PORT, and configure a healthy HTTP path."),
)


def classify_build_error(text: str) -> dict:
    for code, pattern, title, cause, fix in RULES:
        if re.search(pattern, text, re.IGNORECASE):
            location = re.search(r"(?:\./|/app/)?([\w@./-]+\.(?:tsx?|jsx?|py|mts|cts))(?::|\()(\d+)", text)
            return {"code": code, "title": title, "cause": cause, "fix": fix,
                    "file": location.group(1) if location else None,
                    "line": int(location.group(2)) if location else None}
    return {"code": "build_failed", "title": "Deployment failed",
            "cause": "The pipeline stopped before the release was ready.",
            "fix": "Review the log tail and check the build and start commands.", "file": None, "line": None}
