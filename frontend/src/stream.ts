// Single shared WebSocket to /api/v1/stream with reference-counted subscriptions,
// automatic reconnect (exponential backoff) and resubscribe after reconnect.

import {
  API_BASE,
  LOGOUT_EVENT,
  type Bar,
  type BarMessage,
  type FeedStatus,
  type Fill,
  type Order,
  type Snapshot,
  type Timeframe,
} from "./api";

export type ConnectionState = "idle" | "connecting" | "open" | "closed";
type BarListener = (bar: Bar, closed: boolean) => void;

/** Order/fill/balance updates for an account (see backend broker/notify.py). */
export type AccountMessage =
  | { type: "order"; order: Order }
  | { type: "fill"; fill: Fill }
  | { type: "account"; account_id: string }
  | { type: "margin"; account_id: string; kind: "call" | "met" | "liquidation"; message: string }
  | { type: "corporate"; account_id: string; message: string };
type AccountListener = (msg: AccountMessage) => void;

const barKey = (id: string, tf: Timeframe) => `${id}|${tf}`;

export class StreamClient {
  private ws: WebSocket | null = null;
  /** Who the connection is for (the signed-in user's id); null = stopped. */
  private owner: string | null = null;
  private retry = 0;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;

  private quoteRefs = new Map<string, number>();
  private barRefs = new Map<string, number>();
  private quoteListeners = new Map<string, Set<() => void>>();
  private barListeners = new Map<string, Set<BarListener>>();
  private accountListeners = new Map<string, Set<AccountListener>>();
  private statusListeners = new Set<() => void>();
  private stateListeners = new Set<() => void>();

  readonly quotes = new Map<string, Snapshot>();
  /** Bumped on every quote update; lets views that watch many quotes re-render. */
  quoteVersion = 0;
  private quoteVersionListeners = new Set<() => void>();
  statuses: Record<string, FeedStatus> = {};
  state: ConnectionState = "idle";
  /** Increments on every successful (re)connect — lets views refetch history to fill gaps. */
  generation = 0;

  constructor(private readonly makeSocket: (url: string) => WebSocket = (u) => new WebSocket(u)) {}

  /** Connect for the signed-in user (the browser's session cookie authenticates it). */
  start(owner: string): void {
    if (this.owner === owner && this.ws) return;
    this.stop();
    this.owner = owner;
    this.connect();
  }

  stop(): void {
    this.owner = null;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    this.retryTimer = null;
    const ws = this.ws;
    this.ws = null;
    ws?.close(1000);
    this.setState("idle");
  }

  // ---------------------------------------------------------------- subscriptions

  subscribeQuote(id: string, listener: () => void): () => void {
    let set = this.quoteListeners.get(id);
    if (!set) this.quoteListeners.set(id, (set = new Set()));
    set.add(listener);
    const n = (this.quoteRefs.get(id) ?? 0) + 1;
    this.quoteRefs.set(id, n);
    if (n === 1) this.send({ action: "subscribe", instruments: [id] });
    return () => {
      set.delete(listener);
      const left = (this.quoteRefs.get(id) ?? 1) - 1;
      if (left <= 0) {
        this.quoteRefs.delete(id);
        this.send({ action: "unsubscribe", instruments: [id] });
      } else this.quoteRefs.set(id, left);
    };
  }

  subscribeBars(id: string, tf: Timeframe, listener: BarListener): () => void {
    const key = barKey(id, tf);
    let set = this.barListeners.get(key);
    if (!set) this.barListeners.set(key, (set = new Set()));
    set.add(listener);
    const n = (this.barRefs.get(key) ?? 0) + 1;
    this.barRefs.set(key, n);
    if (n === 1) this.send({ action: "subscribe_bars", instrument_id: id, timeframe: tf });
    return () => {
      set.delete(listener);
      const left = (this.barRefs.get(key) ?? 1) - 1;
      if (left <= 0) {
        this.barRefs.delete(key);
        this.send({ action: "unsubscribe_bars", instrument_id: id, timeframe: tf });
      } else this.barRefs.set(key, left);
    };
  }

  subscribeAccount(accountId: string, listener: AccountListener): () => void {
    let set = this.accountListeners.get(accountId);
    if (!set) this.accountListeners.set(accountId, (set = new Set()));
    set.add(listener);
    if (set.size === 1) this.send({ action: "subscribe_account", account_id: accountId });
    return () => {
      set.delete(listener);
      if (set.size === 0) {
        this.accountListeners.delete(accountId);
        this.send({ action: "unsubscribe_account", account_id: accountId });
      }
    };
  }

  onAnyQuote(listener: () => void): () => void {
    this.quoteVersionListeners.add(listener);
    return () => this.quoteVersionListeners.delete(listener);
  }

  onStatus(listener: () => void): () => void {
    this.statusListeners.add(listener);
    return () => this.statusListeners.delete(listener);
  }

  onState(listener: () => void): () => void {
    this.stateListeners.add(listener);
    return () => this.stateListeners.delete(listener);
  }

  // ---------------------------------------------------------------- internals

  private send(msg: unknown): void {
    // Only after auth succeeded; anything earlier is replayed by resubscribe().
    if (this.state === "open" && this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg));
    }
  }

  private setState(state: ConnectionState): void {
    if (state === this.state) return;
    this.state = state;
    this.stateListeners.forEach((l) => l());
  }

  private connect(): void {
    if (!this.owner) return;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = this.makeSocket(`${proto}//${window.location.host}${API_BASE}/stream`);
    this.ws = ws;
    this.setState("connecting");
    ws.onopen = () => ws.send(JSON.stringify({ action: "auth" }));
    ws.onmessage = (ev) => this.handle(ev.data as string);
    ws.onclose = (ev) => {
      if (this.ws !== ws) return; // superseded by stop()/start()
      this.ws = null;
      this.setState("closed");
      if (ev.code === 4401) {
        window.dispatchEvent(new Event(LOGOUT_EVENT));
        return;
      }
      const delay = Math.min(15_000, 500 * 2 ** this.retry++) * (0.5 + Math.random() / 2);
      this.retryTimer = setTimeout(() => this.connect(), delay);
    };
  }

  private resubscribe(): void {
    const ids = [...this.quoteRefs.keys()];
    if (ids.length) this.send({ action: "subscribe", instruments: ids });
    for (const key of this.barRefs.keys()) {
      const [id, tf] = key.split("|");
      this.send({ action: "subscribe_bars", instrument_id: id, timeframe: tf });
    }
    for (const accountId of this.accountListeners.keys()) {
      this.send({ action: "subscribe_account", account_id: accountId });
    }
  }

  private handle(raw: string): void {
    let msg: { type?: string };
    try {
      msg = JSON.parse(raw) as { type?: string };
    } catch {
      return;
    }
    switch (msg.type) {
      case "auth":
        this.retry = 0;
        this.generation++;
        this.setState("open");
        this.resubscribe();
        break;
      case "quote": {
        const q = msg as Snapshot;
        this.quotes.set(q.instrument_id, q);
        this.quoteListeners.get(q.instrument_id)?.forEach((l) => l());
        this.quoteVersion++;
        this.quoteVersionListeners.forEach((l) => l());
        break;
      }
      case "bar": {
        const b = msg as BarMessage;
        this.barListeners.get(barKey(b.instrument_id, b.timeframe))?.forEach((l) =>
          l(b.bar, b.closed),
        );
        break;
      }
      case "order":
      case "fill":
      case "account":
      case "margin":
      case "corporate": {
        const m = msg as AccountMessage;
        const accountId =
          m.type === "order" ? m.order.account_id : m.type === "fill" ? m.fill.account_id : m.account_id;
        this.accountListeners.get(accountId)?.forEach((l) => l(m));
        break;
      }
      case "status": {
        const s = msg as FeedStatus;
        this.statuses = { ...this.statuses, [s.source]: s };
        this.statusListeners.forEach((l) => l());
        break;
      }
    }
  }
}

export const stream = new StreamClient();
