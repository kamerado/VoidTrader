"""Feed reconnect behaviour against a real local WebSocket server."""

import asyncio
import json

import pytest
from websockets.asyncio.server import serve

from voidtrader.marketdata import feed as feed_module
from voidtrader.marketdata.sources.coinbase import CoinbaseFeed
from voidtrader.marketdata.types import FeedState, Trade


def match(price: str) -> str:
    return json.dumps(
        {
            "type": "match",
            "product_id": "BTC-USD",
            "price": price,
            "size": "1",
            "time": "2026-01-02T10:00:00Z",
            "trade_id": 1,
        }
    )


async def wait_for(cond, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


async def test_feed_subscribes_reconnects_and_resubscribes(monkeypatch):
    monkeypatch.setattr(feed_module, "backoff_delay", lambda attempt: 0.01)
    received: list[dict] = []
    connections = 0

    async def handler(ws):
        nonlocal connections
        connections += 1
        this_conn = connections
        async for raw in ws:
            msg = json.loads(raw)
            received.append(msg)
            if msg["type"] == "subscribe":
                await ws.send(match("1.5" if this_conn == 1 else "2.5"))
                if this_conn == 1:
                    await ws.close()  # simulate the provider dropping us

    events, states = [], []

    async def on_event(source, event):
        events.append(event)

    async def on_status(status):
        states.append(status.state)

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        feed = CoinbaseFeed(f"ws://127.0.0.1:{port}", on_event, on_status)
        feed.set_symbols({"BTC-USD"})
        task = asyncio.create_task(feed.run())
        try:
            await wait_for(lambda: len(events) >= 2)
            feed.set_symbols({"BTC-USD", "ETH-USD"})
            await wait_for(lambda: any("ETH-USD" in m.get("product_ids", []) for m in received))
            feed.set_symbols({"ETH-USD"})
            await wait_for(lambda: any(m["type"] == "unsubscribe" for m in received))
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert [e.price for e in events[:2] if isinstance(e, Trade)] == [1.5, 2.5]
    subs = [m for m in received if m["type"] == "subscribe"]
    assert subs[0]["product_ids"] == ["BTC-USD"] and subs[1]["product_ids"] == ["BTC-USD"]
    assert subs[2]["product_ids"] == ["ETH-USD"]
    unsub = next(m for m in received if m["type"] == "unsubscribe")
    assert unsub["product_ids"] == ["BTC-USD"]
    assert states[:4] == [
        FeedState.CONNECTING,
        FeedState.CONNECTED,
        FeedState.DISCONNECTED,
        FeedState.CONNECTING,
    ]
    assert feed.subscribed == {"ETH-USD"}


async def test_idle_feed_does_not_connect():
    states = []

    async def on_status(status):
        states.append(status.state)

    async def on_event(source, event):
        pass

    feed = CoinbaseFeed("ws://127.0.0.1:9", on_event, on_status)
    task = asyncio.create_task(feed.run())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert states == []  # starts IDLE and never tries to connect with nothing to stream
