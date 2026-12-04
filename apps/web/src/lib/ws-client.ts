import {
  ResourceMetrics,
  RuntimeDeltaEvent,
  StreamEnvelope,
  getApiWsBase,
} from "../components/types";
import { requestWsToken } from "./auth-client";

export type WsConnectionState = "idle" | "connecting" | "live" | "reconnecting" | "closed";

export function resolveSessionWsUrl(
  sessionId: string,
  options?: { afterSeq?: number; token?: string | null }
): string {
  const base = getApiWsBase();
  const params = new URLSearchParams();
  if (options?.afterSeq && options.afterSeq > 0) {
    params.set("after_seq", String(options.afterSeq));
  }
  if (options?.token) {
    params.set("token", options.token);
  }
  const qs = params.toString();
  return `${base}/ws/sessions/${sessionId}/stream${qs ? `?${qs}` : ""}`;
}

export interface StreamCallbacks {
  onEnvelope: (envelope: StreamEnvelope) => void;
  onRuntimeDelta?: (delta: RuntimeDeltaEvent) => void;
  onResourceMetrics?: (payload: {
    instance_id: string;
    branch_slug: string;
    metrics: ResourceMetrics;
  }) => void;
  onStateChange?: (state: WsConnectionState) => void;
  onAuthError?: (reason: string) => void;
}

export class BranchBoxStreamClient {
  private readonly sessionId: string;
  private readonly callbacks: StreamCallbacks;
  private socket: WebSocket | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;
  private retryDelayMs = 1000;
  private seenSeq = new Set<number>();
  private lastSeq = 0;

  constructor(sessionId: string, callbacks: StreamCallbacks) {
    this.sessionId = sessionId;
    this.callbacks = callbacks;
  }

  public connect(): void {
    this.disposed = false;
    void this.openSocket(false);
  }

  public disconnect(): void {
    this.disposed = true;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (
      this.socket &&
      (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)
    ) {
      this.socket.close();
    }
    this.socket = null;
    this.callbacks.onStateChange?.("closed");
  }

  private async openSocket(isReconnect: boolean): Promise<void> {
    if (this.disposed) return;
    this.callbacks.onStateChange?.(isReconnect ? "reconnecting" : "connecting");

    const wsToken = await requestWsToken(this.sessionId, ["stream"]);
    if (this.disposed) return;

    const wsUrl = resolveSessionWsUrl(this.sessionId, {
      afterSeq: this.lastSeq,
      token: wsToken,
    });
    const ws = new WebSocket(wsUrl);
    this.socket = ws;

    ws.onopen = () => {
      if (this.disposed) return;
      this.retryDelayMs = 1000;
      this.callbacks.onStateChange?.("live");
    };

    ws.onmessage = (event) => {
      if (this.disposed || typeof event.data !== "string") return;
      try {
        const parsed = JSON.parse(event.data) as StreamEnvelope;
        if (typeof parsed.seq === "number" && parsed.seq > 0) {
          if (this.seenSeq.has(parsed.seq)) {
            return;
          }
          this.seenSeq.add(parsed.seq);
          if (parsed.seq > this.lastSeq) {
            this.lastSeq = parsed.seq;
          }
          if (this.seenSeq.size > 4000) {
            const first = this.seenSeq.values().next().value;
            if (typeof first === "number") {
              this.seenSeq.delete(first);
            }
          }
        }
        if (parsed.type === "runtime_delta" && parsed.payload && typeof parsed.payload === "object") {
          this.callbacks.onRuntimeDelta?.(parsed.payload as RuntimeDeltaEvent);
        } else if (
          parsed.type === "resource_metrics" &&
          parsed.payload &&
          typeof parsed.payload === "object"
        ) {
          this.callbacks.onResourceMetrics?.(
            parsed.payload as {
              instance_id: string;
              branch_slug: string;
              metrics: ResourceMetrics;
            }
          );
        }
        this.callbacks.onEnvelope(parsed);
      } catch {
        // Ignore malformed frames
      }
    };

    ws.onclose = (event) => {
      if (this.disposed) return;
      if (event.code === 1008 || event.code === 4404) {
        this.callbacks.onAuthError?.(event.reason || "WebSocket access closed.");
        this.callbacks.onStateChange?.("closed");
        return;
      }
      this.callbacks.onStateChange?.("reconnecting");
      const delay = this.retryDelayMs;
      this.retryDelayMs = Math.min(this.retryDelayMs * 2, 5000);
      this.reconnectTimer = setTimeout(() => {
        void this.openSocket(true);
      }, delay);
    };

    ws.onerror = () => {
      ws.close();
    };
  }
}
