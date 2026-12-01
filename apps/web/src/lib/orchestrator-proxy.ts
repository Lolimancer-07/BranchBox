import { NextRequest, NextResponse } from "next/server";

let cachedOrchestratorBase: string | null = null;

function getCandidateBases(): string[] {
  const candidates: string[] = [];
  const envUrl = process.env.ORCHESTRATOR_INTERNAL_URL?.trim();
  if (envUrl) {
    candidates.push(envUrl.replace(/\/+$/, ""));
  }
  const publicUrl = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (publicUrl) {
    candidates.push(publicUrl.replace(/\/+$/, ""));
  }
  candidates.push("http://orchestrator:8000", "http://127.0.0.1:8000", "http://localhost:8000");

  const unique: string[] = [];
  if (cachedOrchestratorBase && candidates.includes(cachedOrchestratorBase)) {
    unique.push(cachedOrchestratorBase);
  }
  for (const c of candidates) {
    if (!unique.includes(c)) {
      unique.push(c);
    }
  }
  return unique;
}

export async function proxyToOrchestrator(
  req: NextRequest,
  targetPath: string,
  options?: { timeoutMs?: number }
): Promise<NextResponse> {
  const timeoutMs = options?.timeoutMs ?? 30_000;
  const search = req.nextUrl.search || "";
  const forwardHeaders = new Headers();

  for (const headerName of [
    "content-type",
    "accept",
    "x-github-token",
    "github_token",
    "x-branchbox-admin-key",
    "x-real-ip",
    "x-forwarded-for",
  ]) {
    const val = req.headers.get(headerName);
    if (val) {
      forwardHeaders.set(headerName, val);
    }
  }

  let bodyBytes: ArrayBuffer | undefined;
  if (req.method !== "GET" && req.method !== "HEAD") {
    bodyBytes = await req.arrayBuffer();
  }

  const candidates = getCandidateBases();
  const errors: string[] = [];

  for (const base of candidates) {
    const targetUrl = `${base}${targetPath}${search}`;
    try {
      const upstream = await fetch(targetUrl, {
        method: req.method,
        headers: forwardHeaders,
        body: bodyBytes,
        cache: "no-store",
        signal: AbortSignal.timeout(timeoutMs),
      });

      cachedOrchestratorBase = base;

      const respHeaders = new Headers();
      for (const hName of [
        "content-type",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
        "x-active-sessions",
        "x-max-active-sessions",
        "retry-after",
      ]) {
        const hv = upstream.headers.get(hName);
        if (hv !== null) {
          respHeaders.set(hName, hv);
        }
      }
      respHeaders.set("cache-control", "no-store");

      const payload = await upstream.arrayBuffer();
      return new NextResponse(payload, {
        status: upstream.status,
        headers: respHeaders,
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      errors.push(`${base}: ${msg}`);
      if (cachedOrchestratorBase === base) {
        cachedOrchestratorBase = null;
      }
      if (err instanceof Error && (err.name === "TimeoutError" || err.name === "AbortError")) {
        break;
      }
    }
  }

  return NextResponse.json(
    {
      detail: `Orchestrator unreachable (${errors.join(" | ")})`,
    },
    {
      status: 503,
      headers: { "cache-control": "no-store" },
    }
  );
}
