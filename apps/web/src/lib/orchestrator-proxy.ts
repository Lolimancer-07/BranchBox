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

const FORWARDED_REQUEST_HEADERS = [
  "content-type",
  "accept",
  "cookie",
  "authorization",
  "x-csrf-token",
  "x-github-token",
  "github_token",
  "x-branchbox-admin-key",
  "x-request-id",
  "origin",
] as const;

const FORWARDED_RESPONSE_HEADERS = [
  "content-type",
  "set-cookie",
  "x-request-id",
  "x-ratelimit-limit",
  "x-ratelimit-remaining",
  "x-ratelimit-reset",
  "x-active-sessions",
  "x-max-active-sessions",
  "retry-after",
] as const;

export function buildForwardedHeaders(req: NextRequest): Headers {
  const forwardHeaders = new Headers();
  for (const headerName of FORWARDED_REQUEST_HEADERS) {
    const val = req.headers.get(headerName);
    if (val) {
      forwardHeaders.set(headerName, val);
    }
  }
  return forwardHeaders;
}

export async function proxyToOrchestrator(
  req: NextRequest,
  targetPath: string,
  options?: { timeoutMs?: number }
): Promise<NextResponse> {
  const timeoutMs = options?.timeoutMs ?? 30_000;
  const search = req.nextUrl.search || "";
  const forwardHeaders = buildForwardedHeaders(req);

  let bodyBytes: ArrayBuffer | undefined;
  if (req.method !== "GET" && req.method !== "HEAD") {
    bodyBytes = await req.arrayBuffer();
  }

  const candidates = getCandidateBases();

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
      for (const hName of FORWARDED_RESPONSE_HEADERS) {
        if (hName === "set-cookie") {
          const getSetCookie = (upstream.headers as Headers & { getSetCookie?: () => string[] }).getSetCookie;
          if (typeof getSetCookie === "function") {
            for (const c of getSetCookie.call(upstream.headers)) {
              respHeaders.append("set-cookie", c);
            }
            continue;
          }
        }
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
      detail: "Orchestrator service unavailable. Please retry shortly.",
    },
    {
      status: 503,
      headers: { "cache-control": "no-store" },
    }
  );
}
