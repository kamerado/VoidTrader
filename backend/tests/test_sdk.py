"""Strategy SDK: indicators, parameters, rounding, schedules, loading strategy files."""

from __future__ import annotations

import itertools
import math
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from voidtrader.backtest.loader import load_strategy
from voidtrader.sdk import Strategy
from voidtrader.sdk.indicators import (
    ADX,
    ATR,
    EMA,
    MACD,
    RSI,
    SMA,
    VWAP,
    BollingerBands,
    Highest,
    Lowest,
    Stochastic,
)
from voidtrader.sdk.strategy import InstrumentInfo, Schedule, round_price, round_qty

D = Decimal
PRICES = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03,
          45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64, 46.21, 46.25, 45.71, 46.45]  # fmt: skip


def bar(h: float, low: float, c: float, v: float = 100.0) -> SimpleNamespace:
    return SimpleNamespace(high=h, low=low, close=c, volume=v)


# --------------------------------------------------------------------------- indicators


def test_sma_and_ema() -> None:
    sma, ema = SMA(3), EMA(3)
    out = [sma.update(x) for x in (1.0, 2.0, 3.0, 4.0)]
    assert out == [None, None, 2.0, 3.0]
    assert [ema.update(x) for x in (1.0, 2.0, 3.0)] == [None, None, 2.0]  # seeded with the SMA
    assert ema.update(4.0) == pytest.approx(3.0)  # 2 + 0.5 * (4 - 2)
    assert sma.ready and ema.ready
    with pytest.raises(ValueError):
        SMA(0)


def test_rsi_matches_wilder_definition() -> None:
    # Independent batch computation: Wilder averages of gains and losses.
    period = 14
    changes = [b - a for a, b in itertools.pairwise(PRICES)]
    gains = [max(c, 0) for c in changes]
    losses = [max(-c, 0) for c in changes]
    ag, al = sum(gains[:period]) / period, sum(losses[:period]) / period
    expected = [100 - 100 / (1 + ag / al)]
    for g, lo in zip(gains[period:], losses[period:], strict=True):
        ag, al = (ag * (period - 1) + g) / period, (al * (period - 1) + lo) / period
        expected.append(100 - 100 / (1 + ag / al))
    rsi = RSI(period)
    values = [rsi.update(p) for p in PRICES]
    assert values[:period] == [None] * period
    assert values[period:] == pytest.approx(expected)
    assert RSI(2).update(1.0) is None
    up = RSI(3)
    for x in range(10):
        up.update(float(x))
    assert up.value == 100.0  # no losses at all


def test_macd_bollinger_highest_lowest() -> None:
    macd = MACD(3, 6, 3)
    for p in PRICES:
        macd.update(p)
    assert macd.ready and macd.histogram == pytest.approx(macd.value - macd.signal)  # type: ignore[operator]

    bb = BollingerBands(4, 2)
    for _ in range(4):
        bb.update(10.0)
    assert (bb.lower, bb.middle, bb.upper) == (10.0, 10.0, 10.0)
    bb.update(14.0)  # window 10, 10, 10, 14: mean 11, population sd sqrt(3)
    assert bb.middle == 11.0 and bb.upper == pytest.approx(11 + 2 * math.sqrt(3))

    hi, lo = Highest(3), Lowest(3)
    for x in (5.0, 9.0, 1.0, 4.0):
        hi.update(x)
        lo.update(x)
    assert (hi.value, lo.value) == (9.0, 1.0)


def test_bar_indicators() -> None:
    atr = ATR(2)
    assert atr.update(bar(11, 9, 10)) is None  # true range 2
    assert atr.update(bar(13, 10, 12)) == pytest.approx(2.5)  # TR 3 -> avg (2 + 3) / 2
    assert atr.update(bar(12, 11, 11.5)) == pytest.approx(1.75)  # TR 1 -> 2.5 + (1 - 2.5)/2

    vwap = VWAP()
    vwap.update(bar(10, 10, 10, v=100))
    vwap.update(bar(20, 20, 20, v=300))
    assert vwap.value == pytest.approx(17.5)
    vwap.reset()
    assert vwap.value is None

    st = Stochastic(3, 2)
    for b in (bar(10, 8, 9), bar(12, 9, 11), bar(11, 9, 10)):
        st.update(b)
    assert st.value == pytest.approx((10 - 8) / (12 - 8) * 100)

    adx = ADX(3)
    for i in range(20):  # a steady up-trend: +DI dominates, ADX high
        adx.update(bar(10 + i + 1, 10 + i - 0.5, 10 + i + 0.5))
    assert adx.ready and adx.plus_di > adx.minus_di and adx.value > 50  # type: ignore[operator]


# --------------------------------------------------------------------------- strategy


class Params(Strategy):
    fast: int = 10
    ratio: float = 0.5
    enabled: bool = True
    symbol: str = "AAPL"
    _private: int = 3
    not_a_param = 4


def test_parameters_and_casting() -> None:
    assert list(Params.parameters()) == ["fast", "ratio", "enabled", "symbol"]
    s = Params(fast="20", ratio="0.25", enabled="no")
    assert (s.fast, s.ratio, s.enabled, s.symbol) == (20, 0.25, False, "AAPL")
    assert s.param_values() == {"fast": 20, "ratio": 0.25, "enabled": False, "symbol": "AAPL"}
    with pytest.raises(ValueError, match="unknown parameter"):
        Params(slow=3)
    with pytest.raises(ValueError, match="not a boolean"):
        Params(enabled="maybe")


def test_rounding() -> None:
    info = InstrumentInfo("X", "XNAS", "equity", D("0.01"), D("1"), D("1"))
    assert round_qty(10.9, info) == 10
    assert round_qty(-3.2, info) == 3
    assert round_price(101.235, info) == D("101.24")
    crypto = InstrumentInfo("BTC-USD", "COINBASE", "crypto", D("0.01"), D("0.00000001"), D("0"))
    assert round_qty(0.123456789, crypto) == D("0.12345678")


def test_schedule_every_day_skips_weekends() -> None:
    clock = {"now": datetime(2026, 12, 4, 15, 0, tzinfo=UTC)}  # Friday 10:00 New York
    broker = SimpleNamespace(now=lambda: clock["now"])
    strat = Strategy()
    strat._broker = broker  # type: ignore[assignment]
    sched = Schedule(strat)
    calls: list[str] = []
    sched.every_day("15:55", lambda: calls.append("close"))
    sched.every(minutes=30, fn=lambda: calls.append("tick"))

    assert sched.due(datetime(2026, 12, 4, 15, 29, tzinfo=UTC)) == []
    fns = sched.due(datetime(2026, 12, 4, 21, 0, tzinfo=UTC))  # Friday 16:00 NY
    for fn in fns:
        fn()
    assert calls == ["close", "tick"]  # the 30-minute job fires once, however many were missed
    # Saturday and Sunday 15:55 pass without firing; Monday's does.
    assert len(sched.due(datetime(2026, 12, 6, 23, 0, tzinfo=UTC))) == 1  # only "every"
    monday = sched.due(datetime(2026, 12, 7, 21, 0, tzinfo=UTC))
    assert len(monday) == 2


def test_load_strategy(tmp_path) -> None:
    one = tmp_path / "one.py"
    one.write_text(
        "from voidtrader.sdk import Strategy\nclass Mine(Strategy):\n    n: int = 3\n",
        encoding="utf-8",
    )
    cls = load_strategy(one)
    assert cls.__name__ == "Mine" and cls.parameters()["n"].default == 3

    two = tmp_path / "two.py"
    two.write_text(
        "from voidtrader.sdk import Strategy\nclass A(Strategy): pass\nclass B(Strategy): pass\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="several"):
        load_strategy(two)
    assert load_strategy(two, "B").__name__ == "B"
    with pytest.raises(ValueError, match="no strategy class"):
        load_strategy(two, "C")
    with pytest.raises(ValueError, match="no such file"):
        load_strategy(tmp_path / "missing.py")


def test_examples_load() -> None:
    from pathlib import Path

    root = Path(__file__).parents[1] / "voidtrader" / "sdk" / "examples"
    assert load_strategy(root / "sma_cross.py").__name__ == "SmaCross"
    assert load_strategy(root / "rsi_reversion.py").__name__ == "RsiReversion"
