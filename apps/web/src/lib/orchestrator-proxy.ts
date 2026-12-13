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
  "content-length",
  "accept",
  "cookie",
  "authorization",
  "x-csrf-token",
  "x-github-token",
  "github_token",
  "x-branchbox-admin-key",
  "x-request-id",
  "origin",
  "x-hub-signature-256",
  "x-github-event",
  "x-github-delivery",
] as const;

const FORWARDED_RESPONSE_HEADERS = [
  "content-type",
  "location",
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

type StreamingRequestInit = RequestInit & {
  duplex?: "half";
};

function buildUpstreamResponseHeaders(upstream: Response): Headers {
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
  const isSseUpstream = (upstream.headers.get("content-type") ?? "")
    .toLowerCase()
    .includes("text/event-stream");
  if (isSseUpstream) {
    respHeaders.set("cache-control", "no-cache");
    respHeaders.set("x-accel-buffering", "no");
  } else {
    respHeaders.set("cache-control", "no-store");
  }
  return respHeaders;
}

async function resolveStreamingBase(candidates: string[]): Promise<string> {
  if (cachedOrchestratorBase && candidates.includes(cachedOrchestratorBase)) {
    return cachedOrchestratorBase;
  }
  if (process.env.ORCHESTRATOR_INTERNAL_URL?.trim() && candidates.length > 0) {
    return candidates[0];
  }
  for (const base of candidates) {
    try {
      const probe = await fetch(`${base}/health`, {
        method: "GET",
        cache: "no-store",
        signal: AbortSignal.timeout(1_500),
      });
      if (probe.ok) {
        cachedOrchestratorBase = base;
        return base;
      }
    } catch {
      // Try next candidate
    }
  }
  return candidates[0];
}

export async function proxyToOrchestrator(
  req: NextRequest,
  targetPath: string,
  options?: { timeoutMs?: number; streamBody?: boolean }
): Promise<NextResponse> {
  const contentType = (req.headers.get("content-type") ?? "").toLowerCase();
  const isMultipart = contentType.includes("multipart/form-data");
  const shouldStreamBody =
    req.method !== "GET" &&
    req.method !== "HEAD" &&
    req.body !== null &&
    (Boolean(options?.streamBody) || isMultipart || targetPath === "/api/sessions/upload");
  const acceptsEventStream = (req.headers.get("accept") ?? "")
    .toLowerCase()
    .includes("text/event-stream");
  const isEventStreamRoute = targetPath.endsWith("/stream") || acceptsEventStream;
  const timeoutMs =
    options?.timeoutMs ?? (shouldStreamBody || isEventStreamRoute ? 300_000 : 30_000);
  const search = req.nextUrl.search || "";
  const forwardHeaders = buildForwardedHeaders(req);
  const candidates = getCandidateBases();

  if (shouldStreamBody) {
    const base = await resolveStreamingBase(candidates);
    const targetUrl = `${base}${targetPath}${search}`;
    try {
      const init: StreamingRequestInit = {
        method: req.method,
        headers: forwardHeaders,
        body: req.body,
        duplex: "half",
        redirect: "manual",
        cache: "no-store",
        signal: AbortSignal.timeout(timeoutMs),
      };
      const upstream = await fetch(targetUrl, init);
      cachedOrchestratorBase = base;
      const respHeaders = buildUpstreamResponseHeaders(upstream);
      if (upstream.body) {
        return new NextResponse(upstream.body, {
          status: upstream.status,
          headers: respHeaders,
        });
      }
      const payload = await upstream.arrayBuffer();
      return new NextResponse(payload, {
        status: upstream.status,
        headers: respHeaders,
      });
    } catch {
      if (cachedOrchestratorBase === base) {
        cachedOrchestratorBase = null;
      }
      return NextResponse.json(
        { detail: "Orchestrator service unavailable. Please retry shortly." },
        { status: 503, headers: { "cache-control": "no-store" } }
      );
    }
  }

  let bodyBytes: ArrayBuffer | undefined;
  if (req.method !== "GET" && req.method !== "HEAD") {
    bodyBytes = await req.arrayBuffer();
  }

  for (const base of candidates) {
    const targetUrl = `${base}${targetPath}${search}`;
    try {
      const upstream = await fetch(targetUrl, {
        method: req.method,
        headers: forwardHeaders,
        body: bodyBytes,
        redirect: "manual",
        cache: "no-store",
        signal: AbortSignal.timeout(timeoutMs),
      });

      cachedOrchestratorBase = base;

      const respHeaders = buildUpstreamResponseHeaders(upstream);
      const isSseResponse = (upstream.headers.get("content-type") ?? "")
        .toLowerCase()
        .includes("text/event-stream");
      if ((isSseResponse || targetPath.endsWith("/stream")) && upstream.body) {
        return new NextResponse(upstream.body, {
          status: upstream.status,
          headers: respHeaders,
        });
      }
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
