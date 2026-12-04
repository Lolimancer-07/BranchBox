import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";
import { buildForwardedHeaders } from "../lib/orchestrator-proxy";

describe("Orchestrator Next proxy header sanitation", () => {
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
});
