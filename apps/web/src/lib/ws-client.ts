import {
  ResourceMetrics,
  RuntimeDeltaEvent,
  StreamEnvelope,
  getApiWsBase,
} from "../components/types";

export type WsConnectionState = "idle" | "connecting" | "live" | "reconnecting" | "closed";

export function resolveSessionWsUrl(sessionId: string): string {
  const configured = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (configured) {
    const base = configured
      .replace(/\/+$/, "")
      .replace(/^https:/, "wss:")
      .replace(/^http:/, "ws:");
    return `${base}/ws/sessions/${sessionId}/stream`;
  }
  if (typeof window !== "undefined") {
    const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const { hostname, host, port } = window.location;
    if (port === "" || port === "80" || port === "443") {
      return `${wsProto}//${host}/ws/sessions/${sessionId}/stream`;
    }
    const wsHost = hostname === "0.0.0.0" ? "127.0.0.1" : hostname;
    return `${wsProto}//${wsHost}:8000/ws/sessions/${sessionId}/stream`;
  }
  return `${getApiWsBase()}/ws/sessions/${sessionId}/stream`;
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
}

export class BranchBoxStreamClient {
  private readonly sessionId: string;
  private readonly callbacks: StreamCallbacks;
  private socket: WebSocket | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;
  private retryDelayMs = 1000;
  private seenSeq = new Set<number>();

  constructor(sessionId: string, callbacks: StreamCallbacks) {
    this.sessionId = sessionId;
    this.callbacks = callbacks;
  }

  public connect(): void {
    this.disposed = false;
    this.openSocket(false);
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

  private openSocket(isReconnect: boolean): void {
    if (this.disposed) return;
    this.callbacks.onStateChange?.(isReconnect ? "reconnecting" : "connecting");

    const wsUrl = resolveSessionWsUrl(this.sessionId);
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

    ws.onclose = () => {
      if (this.disposed) return;
      this.callbacks.onStateChange?.("reconnecting");
      const delay = this.retryDelayMs;
      this.retryDelayMs = Math.min(this.retryDelayMs * 2, 5000);
      this.reconnectTimer = setTimeout(() => {
        this.openSocket(true);
      }, delay);
    };

    ws.onerror = () => {
      ws.close();
    };
  }
}
