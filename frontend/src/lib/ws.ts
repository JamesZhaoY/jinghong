import { tr } from "@/i18n";
export type ServerMessage = { event: string; data: any; hub_seq?: number };

type Listener = (msg: ServerMessage) => void;

const WS_MIN = 1000;
const WS_MAX = 30000;
const WS_PING_INTERVAL = 25000;
const WS_STALL = 65000;
const WS_STALL_CHECK = 5000;

class EventSocket {
  private ws: WebSocket | null = null;
  private listeners = new Set<Listener>();
  private attempts = 0;
  private retryTimer: number | undefined;
  private stallTimer: number | undefined;
  private pingTimer: number | undefined;
  private lastAt = 0;
  private lastSeq = 0;
  private hasOpenedOnce = false;
  private allow = true;
  private bound = false;
  private banner: (text: string | null) => void = () => {};

  onBanner(fn: (text: string | null) => void) {
    this.banner = fn;
  }

  subscribe(fn: Listener): () => void {
    this.listeners.add(fn);
    return () => {
      this.listeners.delete(fn);
    };
  }

  private emit(msg: ServerMessage) {
    for (const fn of this.listeners) {
      try {
        fn(msg);
      } catch (err) {
        console.error("ws listener failed", err);
      }
    }
  }

  private delay() {
    const base = Math.min(WS_MAX, WS_MIN * 2 ** this.attempts);
    return base * (1 + Math.random() * 0.2);
  }

  private sendPing() {
    if (this.ws?.readyState === WebSocket.OPEN) {
      try {
        this.ws.send(JSON.stringify({ type: "ping", ts: Date.now() }));
      } catch {
        /* onclose/stall will handle recovery */
      }
    }
  }

  connect() {
    if (!this.allow) return;
    this.teardown();
    this.bindLifecycle();
    const demo = (window as any).__demoSocket;
    const qs = this.hasOpenedOnce && this.lastSeq > 0 ? `?since_seq=${this.lastSeq}` : "";
    const ws: WebSocket =
      typeof demo === "function"
        ? demo()
        : new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/events${qs}`);
    this.ws = ws;
    this.lastAt = Date.now();

    ws.onopen = () => {
      const wasReconnect = this.hasOpenedOnce;
      this.hasOpenedOnce = true;
      this.attempts = 0;
      this.lastAt = Date.now();
      this.banner(null);
      this.startKeepalive();
      if (wasReconnect) {
        this.emit({ event: "ws:reconnected", data: { ts: Date.now(), since_seq: this.lastSeq } });
      }
    };
    ws.onmessage = (ev: MessageEvent) => {
      this.lastAt = Date.now();
      let parsed: ServerMessage | null = null;
      try {
        parsed = JSON.parse(String(ev.data));
      } catch {
        return;
      }
      if (!parsed || typeof parsed.event !== "string") return;
      if (parsed.event === "pong") return;
      if (typeof parsed.hub_seq === "number" && parsed.hub_seq > this.lastSeq) {
        this.lastSeq = parsed.hub_seq;
      }
      if (parsed.event === "resync_required") {
        const curSeq = Number(parsed.data?.current_seq ?? parsed.hub_seq ?? -1);
        if (Number.isFinite(curSeq) && curSeq >= 0) this.lastSeq = curSeq;
        this.emit({
          event: "ws:reconnected",
          data: { ts: Date.now(), resync_required: true, ...(parsed.data || {}) },
        });
        return;
      }
      this.emit(parsed);
    };
    ws.onclose = () => {
      this.stopKeepalive();
      if (this.allow) {
        this.attempts += 1;
        if (this.attempts >= 3) this.banner(tr("连接中断，正在重连（第 {0} 次）…", this.attempts));
        this.retryTimer = window.setTimeout(() => this.connect(), this.delay());
      }
    };
    ws.onerror = () => {
      /* onclose 会接手 */
    };
  }

  private bindLifecycle() {
    if (this.bound) return;
    this.bound = true;
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) return;
      const state = this.ws?.readyState;
      if (state === WebSocket.CONNECTING) return;
      if (state !== WebSocket.OPEN) {
        this.attempts = 0;
        this.connect();
      } else {
        // Expect pong within ~10s of tab wake instead of waiting a full WS_STALL window.
        this.lastAt = Math.min(this.lastAt, Date.now() - (WS_STALL - 10_000));
        this.sendPing();
      }
    });
  }

  private startKeepalive() {
    this.stopKeepalive();
    this.pingTimer = window.setInterval(() => {
      if (!document.hidden) this.sendPing();
    }, WS_PING_INTERVAL);
    this.stallTimer = window.setInterval(() => {
      if (document.hidden) return;
      if (Date.now() - this.lastAt > WS_STALL) {
        this.banner(tr("连接无响应，正在重建…"));
        this.connect();
      }
    }, WS_STALL_CHECK);
  }

  private stopKeepalive() {
    if (this.pingTimer) window.clearInterval(this.pingTimer);
    this.pingTimer = undefined;
    if (this.stallTimer) window.clearInterval(this.stallTimer);
    this.stallTimer = undefined;
  }

  private teardown() {
    if (this.retryTimer) window.clearTimeout(this.retryTimer);
    this.retryTimer = undefined;
    this.stopKeepalive();
    if (this.ws) {
      this.ws.onopen = this.ws.onmessage = this.ws.onclose = this.ws.onerror = null;
      try {
        this.ws.close();
      } catch {
        /* ignore */
      }
      this.ws = null;
    }
  }

  disconnect() {
    this.allow = false;
    this.teardown();
  }
}

export const events = new EventSocket();
