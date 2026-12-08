import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import SecretStr

from voidtrader.core.config import Settings
from voidtrader.marketdata.feed import FatalFeedError, FeedError
from voidtrader.marketdata.sources import SourceUnavailable, build_registry
from voidtrader.marketdata.sources.alpaca import (
    AlpacaSource,
    parse_snapshots,
    parse_stream_message,
)
from voidtrader.marketdata.sources.coinbase import CoinbaseSource, parse_message
from voidtrader.marketdata.types import Quote, Reference, Timeframe, Trade

D = Decimal

# Shapes copied from live Coinbase messages (2026-11-30).
CB_TICKER = {
    "type": "ticker",
    "sequence": 140570653528,
    "product_id": "BTC-USD",
    "price": "58777.04",
    "open_24h": "59429.79",
    "volume_24h": "11354.83256824",
    "best_bid": "58776.99",
    "best_bid_size": "0.01299100",
    "best_ask": "58777.04",
    "best_ask_size": "0.41871050",
    "side": "buy",
    "time": "2026-11-30T21:41:10.118936Z",
    "trade_id": 1152602499,
    "last_size": "0.05785057",
}
CB_MATCH = {
    "type": "match",
    "trade_id": 1152602500,
    "side": "sell",
    "size": "0.00510403",
    "price": "58777.03",
    "product_id": "BTC-USD",
    "sequence": 140570653602,
    "time": "2026-11-30T21:41:10.174142Z",
}


def test_coinbase_ticker_to_quote_and_reference():
    quote, ref = parse_message(CB_TICKER)
    assert isinstance(quote, Quote) and quote.bid == D("58776.99") and quote.ask == D("58777.04")
    assert quote.ask_size == D("0.41871050")
    assert isinstance(ref, Reference) and ref.price == D("59429.79") and ref.kind == "open_24h"


def test_coinbase_matches():
    (tr,) = parse_message(CB_MATCH)
    assert isinstance(tr, Trade) and tr.price == D("58777.03") and not tr.snapshot
    (last,) = parse_message({**CB_MATCH, "type": "last_match"})
    assert last.snapshot


def test_coinbase_errors():
    bad_product = {
        "type": "error",
        "message": "Failed to subscribe",
        "reason": "NOPE-USD is not a valid product",
    }
    assert parse_message(bad_product) == []
    with pytest.raises(FeedError):
        parse_message({"type": "error", "message": "Rate limited", "reason": "slow down"})
    assert parse_message({"type": "subscriptions", "channels": []}) == []


async def test_coinbase_candles_are_chunked_and_exact():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(minutes=450)  # > 300 candles → 2 requests
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = parse_qs(urlparse(str(request.url)).query)
        requests.append(q)
        s = datetime.fromisoformat(q["start"][0])
        e = datetime.fromisoformat(q["end"][0])
        rows, ts = [], s
        while ts < e:
            rows.append([int(ts.timestamp()), 0.1, 0.3, 0.2, 0.30000001, 12.5])
            ts += timedelta(minutes=1)
        return httpx.Response(200, text=json.dumps(rows[::-1]))  # newest first, numbers

    src = CoinbaseSource(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    bars = await src.fetch_bars("BTC-USD", Timeframe.M1, start, end)
    assert len(requests) == 2 and requests[0]["granularity"] == ["60"]
    assert len(bars) == 450 and bars[0].ts == start and bars[-1].ts < end
    assert bars[0].close == D("0.30000001")  # JSON number parsed exactly, not via float
    await src.aclose()


def test_alpaca_stream_numbers_parse_exactly():
    raw = json.dumps(
        [
            {
                "T": "q",
                "S": "AAPL",
                "bx": "V",
                "bp": 187.12,
                "bs": 2,
                "ax": "V",
                "ap": 187.13,
                "as": 3,
                "t": "2026-01-02T14:30:00.123456789Z",
                "c": ["R"],
                "z": "C",
            },
            {
                "T": "t",
                "S": "AAPL",
                "i": 52983525029461,
                "x": "V",
                "p": 187.125,
                "s": 100,
                "t": "2026-01-02T14:30:00.2Z",
                "c": ["@"],
                "z": "C",
            },
            {"T": "subscription", "trades": ["AAPL"]},
        ]
    )
    quote, tr = parse_stream_message(raw)
    assert quote.bid == D("187.12") and quote.ask == D("187.13")
    assert tr.price == D("187.125") and tr.size == D(100)


@pytest.mark.parametrize(("code", "exc"), [(402, FatalFeedError), (406, FeedError)])
def test_alpaca_errors(code, exc):
    with pytest.raises(exc):
        parse_stream_message(json.dumps([{"T": "error", "code": code, "msg": "nope"}]))


def test_alpaca_snapshots():
    data = {
        "AAPL": {
            "latestTrade": {"t": "2026-01-02T20:59:59Z", "p": 190.5, "s": 10, "i": 1},
            "latestQuote": {
                "t": "2026-01-02T21:00:00Z",
                "bp": 190.4,
                "bs": 1,
                "ap": 190.6,
                "as": 2,
            },
            "prevDailyBar": {
                "t": "2026-01-01T05:00:00Z",
                "o": 1,
                "h": 1,
                "l": 1,
                "c": 188.0,
                "v": 1,
            },
        },
        "ZZZZ": None,
    }
    events = parse_snapshots(json.loads(json.dumps(data), parse_float=D))
    kinds = {type(e).__name__ for e in events}
    assert kinds == {"Quote", "Trade", "Reference"}
    trade = next(e for e in events if isinstance(e, Trade))
    assert trade.snapshot  # historical: must not be counted into live bars


async def test_alpaca_bars_paginate_and_send_auth_headers():
    pages = [
        {
            "bars": [
                {
                    "t": "2026-01-02T14:30:00Z",
                    "o": 1.1,
                    "h": 1.2,
                    "l": 1.0,
                    "c": 1.15,
                    "v": 100,
                    "n": 5,
                }
            ],
            "next_page_token": "p2",
        },
        {
            "bars": [
                {
                    "t": "2026-01-02T14:31:00Z",
                    "o": 1.15,
                    "h": 1.2,
                    "l": 1.1,
                    "c": 1.2,
                    "v": 50,
                    "n": 2,
                }
            ],
            "next_page_token": None,
        },
    ]
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=json.dumps(pages[len(seen) - 1]))

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"APCA-API-KEY-ID": "k", "APCA-API-SECRET-KEY": "s"},
    )
    src = AlpacaSource("k", "s", client=client)
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    bars = await src.fetch_bars("AAPL", Timeframe.M1, start, start + timedelta(minutes=2))
    assert [b.close for b in bars] == [D("1.15"), D("1.2")]
    assert "page_token=p2" in str(seen[1].url) and "feed=iex" in str(seen[0].url)
    assert seen[0].headers["APCA-API-KEY-ID"] == "k"
    await src.aclose()


def test_registry_without_alpaca_keys():
    s = Settings(env="test", api_key=SecretStr("x"), alpaca_key_id=SecretStr(""))
    reg = build_registry(s)
    assert reg.for_exchange("COINBASE").name == "coinbase"
    assert reg.for_exchange("XNAS") is None
    assert "alpaca" in reg.disabled

    s2 = Settings(
        env="test",
        api_key=SecretStr("x"),
        alpaca_key_id=SecretStr("k"),
        alpaca_secret_key=SecretStr("s"),
    )
    assert build_registry(s2).for_exchange("XNAS").name == "alpaca"


def test_alpaca_zero_price_means_no_quote_on_that_side():
    raw = json.dumps(
        [
            {
                "T": "q",
                "S": "AAPL",
                "bp": 331.62,
                "bs": 1,
                "ap": 0,
                "as": 0,
                "t": "2026-12-03T23:00:00Z",
            }
        ]
    )
    (quote,) = parse_stream_message(raw)
    assert quote.bid == D("331.62") and quote.ask is None and quote.ask_size is None


async def test_rate_limited_requests_are_retried(monkeypatch):
    from voidtrader.marketdata.sources import base

    monkeypatch.setattr(base, "RETRY_BASE", 0.0)
    answers = [429, 429, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        code = answers.pop(0)
        return httpx.Response(code, text="[]" if code == 200 else "slow down")

    src = CoinbaseSource(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert await src.fetch_bars("BTC-USD", Timeframe.D1, start, start + timedelta(days=2)) == []
    assert answers == []  # two refusals, then the answer
    # Still refused after every retry: a clear error, not a hang.
    monkeypatch.setattr(base, "RETRIES", 1)
    answers[:] = [429, 429]
    with pytest.raises(SourceUnavailable, match="429"):
        await src.fetch_bars("BTC-USD", Timeframe.D1, start, start + timedelta(days=2))
    await src.aclose()


def test_retry_delay_honours_retry_after():
    from voidtrader.marketdata.sources.base import retry_delay

    assert retry_delay(httpx.Response(429), 0) == 1.0
    assert retry_delay(httpx.Response(429), 3) == 8.0
    assert retry_delay(httpx.Response(429, headers={"Retry-After": "5"}), 0) == 5.0
    assert retry_delay(httpx.Response(429, headers={"Retry-After": "600"}), 0) == 60.0


def _minute_bars_handler(log: list[dict[str, list[str]]], refuse_sip: bool = False):
    """Alpaca bars endpoint: one bar per minute of the asked range; records each query."""

    def handler(request: httpx.Request) -> httpx.Response:
        q = parse_qs(urlparse(str(request.url)).query)
        log.append(q)
        if refuse_sip and q["feed"] == ["sip"]:
            return httpx.Response(
                403, text='{"message":"subscription does not permit querying recent SIP data"}'
            )
        s, e = datetime.fromisoformat(q["start"][0]), datetime.fromisoformat(q["end"][0])
        rows, ts = [], s
        while ts < e:
            rows.append(
                {"t": ts.isoformat().replace("+00:00", "Z"), "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
            )
            ts += timedelta(minutes=1)
        return httpx.Response(200, text=json.dumps({"bars": rows, "next_page_token": None}))

    return handler


async def test_alpaca_history_from_sip_with_the_last_minutes_from_iex():
    now = datetime(2026, 1, 2, 15, 0, 30, tzinfo=UTC)
    log: list[dict[str, list[str]]] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_minute_bars_handler(log)))
    src = AlpacaSource("k", "s", client=client, history_feed="sip", now=lambda: now)
    assert src.cache_key == "alpaca-sip"
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    bars = await src.fetch_bars("AAPL", Timeframe.M1, start, now)
    # Up to 15:00 - 16 min (14:44) from SIP, the rest from IEX; no gap, no overlap.
    assert [(q["feed"][0], q["start"][0][11:16], q["end"][0][11:16]) for q in log] == [
        ("sip", "14:30", "14:44"),
        ("iex", "14:44", "15:00"),
    ]
    assert len(bars) == 31 and len({b.ts for b in bars}) == 31
    # Old history only: one SIP request.
    log.clear()
    await src.fetch_bars("AAPL", Timeframe.M1, start, start + timedelta(minutes=5))
    assert [q["feed"] for q in log] == [["sip"]]
    # Only recent bars: IEX alone.
    log.clear()
    await src.fetch_bars("AAPL", Timeframe.M1, now - timedelta(minutes=5), now)
    assert [q["feed"] for q in log] == [["iex"]]
    await src.aclose()


async def test_alpaca_falls_back_to_iex_when_sip_is_refused():
    now = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
    log: list[dict[str, list[str]]] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_minute_bars_handler(log, True)))
    src = AlpacaSource("k", "s", client=client, history_feed="sip", now=lambda: now)
    start = datetime(2026, 1, 2, 14, 0, tzinfo=UTC)
    bars = await src.fetch_bars("AAPL", Timeframe.M1, start, now)
    assert len(bars) == 60
    assert [q["feed"] for q in log] == [["sip"], ["iex"]]
    assert src.history_feed == "iex" and src.cache_key == "alpaca"  # for good
    log.clear()
    await src.fetch_bars("AAPL", Timeframe.M1, start, now)
    assert [q["feed"] for q in log] == [["iex"]]
    await src.aclose()


def test_registry_reads_the_history_feed():
    settings = Settings(
        api_key=SecretStr("x"),
        alpaca_key_id=SecretStr("k"),
        alpaca_secret_key=SecretStr("s"),
        alpaca_history_feed="iex",
    )
    src = build_registry(settings).sources["alpaca"]
    assert isinstance(src, AlpacaSource) and src.history_feed == "iex" and src.feed == "iex"
    default = build_registry(
        Settings(
            api_key=SecretStr("x"), alpaca_key_id=SecretStr("k"), alpaca_secret_key=SecretStr("s")
        )
    )
    assert default.sources["alpaca"].cache_key == "alpaca-sip"
