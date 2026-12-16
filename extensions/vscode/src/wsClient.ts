import WebSocket from "ws";

import { buildWebSocketUrl } from "./routeEncoding.js";
import type { WsMessage } from "./types.js";

export interface SocketLike {
  on(event: "open", listener: () => void): void;
  on(event: "message", listener: (data: WebSocket.RawData) => void): void;
  on(event: "close", listener: () => void): void;
  on(event: "error", listener: (err: Error) => void): void;
  close(): void;
}

export type SocketFactory = (url: string) => SocketLike;

export function parseWsMessage(raw: string): WsMessage | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return null;
  }
  const obj = parsed as Record<string, unknown>;
  if (typeof obj.type !== "string") {
    return null;
  }
  if (obj.type === "connected" && Array.isArray(obj.projects)) {
    const projects = obj.projects
      .filter((p): p is Record<string, unknown> => Boolean(p) && typeof p === "object")
      .filter((p) => typeof p.id === "string")
      .map((p) => ({
        id: p.id as string,
        name: typeof p.name === "string" ? p.name : null,
        revision: typeof p.revision === "number" ? p.revision : 0,
      }));
    return { type: "connected", projects };
  }
  if (
    obj.type === "graph_updated" &&
    typeof obj.project === "string" &&
    typeof obj.revision === "number"
  ) {
    return {
      type: "graph_updated",
      project: obj.project,
      revision: obj.revision,
      added_count: typeof obj.added_count === "number" ? obj.added_count : undefined,
      modified_count:
        typeof obj.modified_count === "number" ? obj.modified_count : undefined,
      removed_count:
        typeof obj.removed_count === "number" ? obj.removed_count : undefined,
      affected_modules: Array.isArray(obj.affected_modules)
        ? obj.affected_modules.filter((m): m is string => typeof m === "string")
        : undefined,
    };
  }
  return obj as WsMessage;
}

export class NeuroCodeWsClient {
  private readonly getBaseUrl: () => string;
  private readonly socketFactory: SocketFactory;
  private readonly onMessage: (msg: WsMessage) => void;
  private readonly onStatusChange?: (connected: boolean) => void;
  private socket: SocketLike | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;
  private backoffMs = 1000;

  constructor(opts: {
    getBaseUrl: () => string;
    onMessage: (msg: WsMessage) => void;
    onStatusChange?: (connected: boolean) => void;
    socketFactory?: SocketFactory;
  }) {
    this.getBaseUrl = opts.getBaseUrl;
    this.onMessage = opts.onMessage;
    this.onStatusChange = opts.onStatusChange;
    this.socketFactory = opts.socketFactory ?? ((url) => new WebSocket(url));
  }

  connect(): void {
    if (this.disposed || this.socket !== null) {
      return;
    }
    this.clearReconnectTimer();
    let wsUrl: string;
    try {
      wsUrl = buildWebSocketUrl(this.getBaseUrl());
    } catch {
      return;
    }

    const sock = this.socketFactory(wsUrl);
    this.socket = sock;

    sock.on("open", () => {
      if (this.disposed || this.socket !== sock) {
        return;
      }
      this.backoffMs = 1000;
      this.onStatusChange?.(true);
    });

    sock.on("message", (raw) => {
      if (this.disposed || this.socket !== sock) {
        return;
      }
      const text =
        typeof raw === "string"
          ? raw
          : Buffer.isBuffer(raw)
            ? raw.toString("utf8")
            : Array.isArray(raw)
              ? Buffer.concat(raw).toString("utf8")
              : Buffer.from(raw).toString("utf8");
      const msg = parseWsMessage(text);
      if (msg) {
        this.onMessage(msg);
      }
    });

    sock.on("close", () => {
      if (this.socket === sock) {
        this.socket = null;
        this.onStatusChange?.(false);
        this.scheduleReconnect();
      }
    });

    sock.on("error", () => {
      if (this.socket === sock) {
        try {
          sock.close();
        } catch {
          // ignore close errors during teardown
        }
      }
    });
  }

  reconnect(): void {
    if (this.disposed) {
      return;
    }
    this.disconnect();
    this.backoffMs = 1000;
    this.connect();
  }

  disconnect(): void {
    this.clearReconnectTimer();
    const sock = this.socket;
    this.socket = null;
    if (sock) {
      try {
        sock.close();
      } catch {
        // ignore close error
      }
    }
  }

  dispose(): void {
    this.disposed = true;
    this.disconnect();
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (this.disposed || this.reconnectTimer !== null) {
      return;
    }
    const delay = this.backoffMs;
    this.backoffMs = Math.min(this.backoffMs * 2, 15000);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }
}
