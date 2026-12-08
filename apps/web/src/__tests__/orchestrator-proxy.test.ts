import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { buildForwardedHeaders, proxyToOrchestrator } from "../lib/orchestrator-proxy";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("Orchestrator Next proxy header sanitation & streaming", () => {
  it("forwards auth/csrf headers and strips spoofable client IP headers", () => {
    const req = new NextRequest("http://localhost:3002/api/sessions", {
      headers: {
        cookie: "__Host-branchbox_auth=abc",
        authorization: "Bearer tok123",
        "x-csrf-token": "csrf456",
        "x-forwarded-for": "1.2.3.4",
        "x-real-ip": "5.6.7.8",
      },
    });
    const fwd = buildForwardedHeaders(req);
    expect(fwd.get("cookie")).toBe("__Host-branchbox_auth=abc");
    expect(fwd.get("authorization")).toBe("Bearer tok123");
    expect(fwd.get("x-csrf-token")).toBe("csrf456");
    expect(fwd.get("x-forwarded-for")).toBeNull();
    expect(fwd.get("x-real-ip")).toBeNull();
  });

  it("streams multipart upload bodies with duplex=half without calling arrayBuffer or formData", async () => {
    vi.stubEnv("ORCHESTRATOR_INTERNAL_URL", "http://orchestrator:8000");

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ session_id: "up123", source_type: "upload" }), {
        status: 201,
        headers: {
          "content-type": "application/json",
          "x-ratelimit-limit": "5",
          "x-ratelimit-remaining": "4",
        },
      })
    );
    vi.stubGlobal("fetch", fetchMock);

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("PK\x03\x04dummy"));
        controller.close();
      },
    });
    const req = new NextRequest("http://localhost:3002/api/sessions/upload", {
      method: "POST",
      headers: {
        "content-type": "multipart/form-data; boundary=----bbBoundary",
        "content-length": "1234",
        cookie: "branchbox_auth=tok",
        "x-csrf-token": "csrf",
      },
      body: stream,
      duplex: "half",
    } as ConstructorParameters<typeof NextRequest>[1]);

    const arrayBufSpy = vi.spyOn(req, "arrayBuffer");
    const formDataSpy = vi.spyOn(req, "formData");

    const resp = await proxyToOrchestrator(req, "/api/sessions/upload", { streamBody: true });

    expect(resp.status).toBe(201);
    expect(resp.headers.get("x-ratelimit-remaining")).toBe("4");
    expect(arrayBufSpy).not.toHaveBeenCalled();
    expect(formDataSpy).not.toHaveBeenCalled();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [targetUrl, init] = fetchMock.mock.calls[0] as [string, RequestInit & { duplex?: string }];
    expect(targetUrl).toBe("http://orchestrator:8000/api/sessions/upload");
    expect(init.duplex).toBe("half");
    const fwdHeaders = init.headers as Headers;
    expect(fwdHeaders.get("content-type")).toBe("multipart/form-data; boundary=----bbBoundary");
    expect(fwdHeaders.get("content-length")).toBe("1234");
  });
});
