import { afterEach, describe, expect, it, vi } from "vitest";
import { LOGOUT_EVENT } from "./api";
import { StreamClient } from "./stream";
import { FakeSocket } from "./test-utils";

function client() {
  FakeSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeSocket);
  return new StreamClient((url) => new FakeSocket(url) as unknown as WebSocket);
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("StreamClient", () => {
  it("authenticates first and replays subscriptions after auth", () => {
    const c = client();
    const onQuote = vi.fn();
    c.subscribeQuote("a", onQuote); // before connecting: queued, not sent
    c.start("key");
    const ws = FakeSocket.instances[0]!;
    expect(ws.url).toMatch(/\/api\/v1\/stream$/);
    ws.open();
    expect(ws.sent).toEqual([{ action: "auth" }]); // the session cookie signs it in
    ws.receive({ type: "auth", ok: true });
    expect(ws.sent.at(-1)).toEqual({ action: "subscribe", instruments: ["a"] });
    expect(c.state).toBe("open");

    ws.receive({ type: "quote", instrument_id: "a", bid: "1" });
    expect(onQuote).toHaveBeenCalledTimes(1);
    expect(c.quotes.get("a")?.bid).toBe("1");
    c.stop();
  });

  it("reference-counts subscriptions", () => {
    const c = client();
    c.start("key");
    const ws = FakeSocket.instances[0]!;
    ws.open();
    ws.receive({ type: "auth", ok: true });
    const u1 = c.subscribeBars("a", "1m", () => {});
    const u2 = c.subscribeBars("a", "1m", () => {});
    const subs = ws.sent.filter((m) => (m as { action: string }).action === "subscribe_bars");
    expect(subs).toHaveLength(1);
    u1();
    expect(ws.sent.at(-1)).toEqual({ action: "subscribe_bars", instrument_id: "a", timeframe: "1m" });
    u2();
    expect(ws.sent.at(-1)).toEqual({ action: "unsubscribe_bars", instrument_id: "a", timeframe: "1m" });
    c.stop();
  });

  it("reconnects with backoff and resubscribes; bumps generation", () => {
    vi.useFakeTimers();
    const c = client();
    c.subscribeQuote("a", () => {});
    c.start("key");
    const first = FakeSocket.instances[0]!;
    first.open();
    first.receive({ type: "auth", ok: true });
    expect(c.generation).toBe(1);

    first.close(1006); // network drop
    expect(c.state).toBe("closed");
    vi.advanceTimersByTime(20_000);
    const second = FakeSocket.instances[1]!;
    second.open();
    second.receive({ type: "auth", ok: true });
    expect(second.sent).toContainEqual({ action: "subscribe", instruments: ["a"] });
    expect(c.generation).toBe(2);
    c.stop();
  });

  it("signs out instead of retrying when the key is rejected", () => {
    vi.useFakeTimers();
    const c = client();
    const logout = vi.fn();
    window.addEventListener(LOGOUT_EVENT, logout);
    c.start("bad");
    FakeSocket.instances[0]!.close(4401);
    vi.advanceTimersByTime(60_000);
    expect(logout).toHaveBeenCalledTimes(1);
    expect(FakeSocket.instances).toHaveLength(1);
    window.removeEventListener(LOGOUT_EVENT, logout);
    c.stop();
  });
});
