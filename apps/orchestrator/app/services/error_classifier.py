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
    ("node_module_missing", r"Cannot find module|Module not found: Can't resolve|ERR_MODULE_NOT_FOUND", "Node module is missing", "An imported package or source path could not be resolved.", "Check dependency declarations, path casing, and workspace package installation."),
    ("typescript_error", r"error TS\d+|Type error:|TypeScript error", "TypeScript check failed", "The compiler found an incompatible type.", "Fix the reported type error and run the build locally."),
    ("eslint_error", r"ESLint.*error|\d+:\d+\s+Error:.*[\w@-]+/[\w.-]+", "Lint check failed", "A configured lint rule rejected the source.", "Fix the reported lint rule or explicitly adjust the project's lint configuration."),
    ("loopback_bind", r"only listening on 127\.0\.0\.1|bound to localhost|must listen on 0\.0\.0\.0", "Server is bound to localhost", "The health probe cannot reach a loopback-only server.", "Bind the server to 0.0.0.0 and use the PORT environment variable."),
    ("port_in_use", r"\bEADDRINUSE\b|address already in use", "Port is already in use", "Two processes are trying to listen on the same port.", "Start one web server on PORT or assign distinct ports to secondary services."),
    ("disk_full", r"\bENOSPC\b|no space left on device", "Build disk is full", "BuildKit has insufficient disk space.", "Prune unused build caches and images, then retry."),
    ("permission_denied", r"\bEACCES\b|PermissionError|permission denied", "File permission denied", "The process cannot access a required file.", "Check ownership and executable permissions; use writable mount paths for generated files."),
    ("dependency_conflict", r"\bERESOLVE\b|ResolutionImpossible|conflicting dependencies", "Dependency versions conflict", "The dependency resolver could not satisfy all version constraints.", "Align conflicting dependency versions and regenerate the lockfile."),
    ("package_unavailable", r"No matching distribution|could not find a version|ERR_PNPM_NO_MATCHING_VERSION|\bETARGET\b", "Package version is unavailable", "The requested package has no compatible release for this runtime or ARM architecture.", "Choose a supported package version and verify Linux ARM64 wheel availability."),
    ("network_error", r"\bENOTFOUND\b|\bEAI_AGAIN\b|\bETIMEDOUT\b|TLS handshake timeout", "Dependency download failed", "A registry or host could not be reached.", "Check registry availability and the build egress allowlist, then retry."),
    ("private_package_auth", r"\bE401\b|ERR_PNPM_FETCH_401|401 Unauthorized|authentication required", "Package registry needs credentials", "A private dependency rejected authentication.", "Add the registry token as a build secret and reference it from the package manager configuration."),
    ("node_version", r"\bEBADENGINE\b|unsupported engine|requires Node\.js", "Node version is incompatible", "A dependency requires a different Node version.", "Declare a supported Node version in package.json engines or a Dockerfile."),
    (
        "python_circular_import",
        r"cannot import name\b[^\n]+\bfrom partially initialized module|most likely due to a circular import",
        "Python circular import detected",
        "Two or more Python modules import each other at import time, leaving a partially initialized module.",
        "Move the circular import inside the function that uses it or extract shared definitions into a separate module.",
    ),
    (
        "python_runtime_error",
        r"ModuleNotFoundError:\s*No module named\b|ImportError:\s*(?:cannot import name|No module named)\b|NameError:|AttributeError:|IndentationError:|(?:File\s+\"[^\"]+\.py\",\s*line\s+\d+[\s\S]{0,400}SyntaxError:)|SyntaxError:\s*(?:invalid syntax|unterminated|unexpected EOF|cannot assign|positional argument|leading zeros|f-string|non-default argument)|Traceback \(most recent call last\):[\s\S]{0,600}(?:TypeError:|ValueError:|KeyError:|RuntimeError:|ZeroDivisionError:)",
        "Python runtime or import error",
        "The Python application failed at startup due to a missing module, syntax error, or runtime exception.",
        "Install the missing dependency in requirements.txt/pyproject.toml or fix the reported Python file and line.",
    ),
    ("syntax_error", r"SyntaxError:|Parsing ecmascript source code failed|IndentationError:", "Source syntax is invalid", "The parser could not read a source file.", "Fix the syntax at the reported file and line."),
    (
        "missing_binary_or_command",
        r"(?:/app/bin/[^\s:'\"]+[^\n]*(?:no such file or directory|not found|cannot execute|permission denied|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b)|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b[^\n]*(?:/app/bin/|no such file or directory|not found|command not found)?|/app/bin/[^\s:'\"]+[\s\S]{0,400}exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b|exit(?:ed)?(?:\s+with)?(?:\s+status|\s+code)?\s*[:=]?\s*127\b[\s\S]{0,400}/app/bin/[^\s:'\"]+|(?:/bin/sh|/bin/bash|supervisord|exec)[^\n]*(?:no such file or directory|command not found|not found))",
        "Missing binary or start command",
        "A required binary or startup command was missing or exited with status 127.",
        "Verify compilation/installation succeeds and configure a valid build_cmd/start_cmd override.",
    ),
    ("c_library_unsupported", r"C/C\+\+ library or CLI (?:repo|repository) detected|no runnable web server found", "Unsupported C/C++ library or CLI repository", "This repository builds a native C/C++ library or CLI tool with no runnable web server.", "Import a web application repository or provide a Dockerfile / .branchbox.yml defining an HTTP service."),
    ("missing_script", r"Missing script:|ERR_PNPM_NO_SCRIPT|Command .* not found", "Build script is missing", "The configured command does not exist.", "Check Root Directory and set an existing build or start script."),
    ("native_compile", r"gyp ERR!|fatal error:.*No such file|unable to execute.*gcc", "Native compilation failed", "A native dependency needs a compiler or system library.", "Install the required toolchain and headers in a Dockerfile, or use a compatible prebuilt package."),
    (
        "missing_backing_service",
        r"(?:PrismaClientInitializationError|(?:postgres(?:ql)?|psycopg|pgbouncer|mysql|pymysql|mariadb|redis|ioredis|mongo(?:db)?|pymongo|database_url|redis_url)[^\n]{0,200}(?:econnrefused|connection refused|could not connect|connect etimedout|enotfound|eai_again|name or service not known|could not translate host name|temporary failure in name resolution|password authentication failed|authentication failed|noauth|wrongpass|connection reset|failed to connect)|(?:econnrefused|connection refused|could not connect to server|connect etimedout|name or service not known|could not translate host name|password authentication failed|authentication failed|noauth|wrongpass)[^\n]{0,200}(?:postgres(?:ql)?|psycopg|pgbouncer|mysql|pymysql|mariadb|redis|ioredis|mongo(?:db)?|pymongo|database_url|redis_url|:5432\b|:6432\b|:6379\b|:3306\b|:27017\b))",
        "Backing service connection failed",
        "The application cannot connect to its configured Postgres, MySQL, Redis, or MongoDB service.",
        "Verify DATABASE_URL / REDIS_URL credentials, attach Managed Postgres/Redis, or enable the required backing service.",
    ),
    ("static_output_missing", r"output directory.*(?:missing|not found)|could not find.*(?:dist|BUILD_ID)|no production build", "Build output is missing", "The expected output directory was not produced.", "Check Build Command and Output Directory relative to Root Directory."),
    ("build_timeout", r"build.*timed out|build.*timeout|deadline exceeded", "Build timed out", "The build did not finish within its time limit.", "Check for interactive commands, hanging downloads, or excessive build parallelism."),
    ("health_timeout", r"health.*(?:timed out|timeout|failed)|not become ready", "Health check failed", "The server did not return a healthy HTTP response.", "Check Start Command, listen on 0.0.0.0:$PORT, and configure a healthy HTTP path."),
)


def _extract_error_location(text: str) -> tuple[str | None, int | None]:
    # Prefer innermost Python traceback File "...", line N location inside the app/workspace.
    py_locs = re.findall(r'File\s+"([^"]+\.py)",\s*line\s+(\d+)', text)
    if py_locs:
        app_locs = [loc for loc in py_locs if "/site-packages/" not in loc[0] and "/usr/lib/" not in loc[0]]
        raw_path, raw_line = (app_locs[-1] if app_locs else py_locs[-1])
        clean_path = re.sub(r"^(?:/app/|/workspace/|\./)", "", raw_path)
        return clean_path, int(raw_line)
    location = re.search(r"(?:\./|/app/|/workspace/)?([\w@./-]+\.(?:tsx?|jsx?|py|mts|cts))(?::|\()(\d+)", text)
    if location:
        return location.group(1), int(location.group(2))
    return None, None


def classify_build_error(text: str) -> dict:
    for code, pattern, title, cause, fix in RULES:
        if re.search(pattern, text, re.IGNORECASE):
            err_file, err_line = _extract_error_location(text)
            eff_cause = cause
            eff_fix = fix
            if code == "python_runtime_error":
                mod_match = re.search(r"No module named\s+['\"]([^'\"]+)['\"]", text)
                if mod_match:
                    mod_name = mod_match.group(1)
                    eff_cause = f"Missing Python module '{mod_name}' prevented startup."
                    eff_fix = f"Add '{mod_name}' to requirements.txt or pyproject.toml and redeploy."
            return {
                "code": code,
                "title": title,
                "cause": eff_cause,
                "fix": eff_fix,
                "file": err_file,
                "line": err_line,
            }
    return {"code": "build_failed", "title": "Deployment failed",
            "cause": "The pipeline stopped before the release was ready.",
            "fix": "Review the log tail and check the build and start commands.", "file": None, "line": None}
