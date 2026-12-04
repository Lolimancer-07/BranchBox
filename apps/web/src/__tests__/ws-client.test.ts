import { afterEach, describe, expect, it } from "vitest";
import { getApiWsBase } from "../components/types";
import { resolveSessionWsUrl } from "../lib/ws-client";

const originalWindow = globalThis.window;

describe("WebSocket URL resolution", () => {
  afterEach(() => {
    Object.defineProperty(globalThis, "window", {
      value: originalWindow,
      configurable: true,
    });
    delete process.env.NEXT_PUBLIC_API_URL;
  });

  it("uses same-origin wss host without :8000 on HTTPS reverse proxy", () => {
    Object.defineProperty(globalThis, "window", {
      value: {
        location: {
          protocol: "https:",
          hostname: "branchbox.dev",
          host: "branchbox.dev",
          port: "",
        },
      },
      configurable: true,
    });
    expect(getApiWsBase()).toBe("wss://branchbox.dev");
    expect(resolveSessionWsUrl("abc", { afterSeq: 42, token: "ws-tok" })).toBe(
      "wss://branchbox.dev/ws/sessions/abc/stream?after_seq=42&token=ws-tok"
    );
  });

  it("uses same-origin non-8000 custom port on HTTPS proxies", () => {
    Object.defineProperty(globalThis, "window", {
      value: {
        location: {
          protocol: "https:",
          hostname: "branchbox.dev",
          host: "branchbox.dev:8443",
          port: "8443",
        },
      },
      configurable: true,
    });
    expect(getApiWsBase()).toBe("wss://branchbox.dev:8443");
  });

  it("maps direct localhost Next dev port 3002 to local backend 8000", () => {
    Object.defineProperty(globalThis, "window", {
      value: {
        location: {
          protocol: "http:",
          hostname: "127.0.0.1",
          host: "127.0.0.1:3002",
          port: "3002",
        },
      },
      configurable: true,
    });
    expect(getApiWsBase()).toBe("ws://127.0.0.1:8000");
  });
});
