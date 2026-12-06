"""Streaming technical indicators: feed one value (or bar) at a time, read ``.value``.

Each update is O(1), so the same objects work in backtests and live bots. ``.ready`` is
False until enough data has arrived (``.value`` is None until then). Formulas follow the
standard definitions (Wilder's smoothing for RSI, ATR and ADX), matching TradingView.

    sma = SMA(20)
    for bar in bars:
        sma.update(bar.close)
        if sma.ready: ...
"""

from __future__ import annotations

import math
from collections import deque
from typing import Protocol


class BarLike(Protocol):
    @property
    def high(self) -> float: ...
    @property
    def low(self) -> float: ...
    @property
    def close(self) -> float: ...
    @property
    def volume(self) -> float: ...


class Indicator:
    value: float | None = None

    @property
    def ready(self) -> bool:
        return self.value is not None

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.value})"


class SMA(Indicator):
    """Simple moving average of the last ``period`` values."""

    def __init__(self, period: int) -> None:
        if period < 1:
            raise ValueError("period must be >= 1")
        self.period = period
        self._window: deque[float] = deque(maxlen=period)
        self._sum = 0.0

    def update(self, x: float) -> float | None:
        if len(self._window) == self.period:
            self._sum -= self._window[0]
        self._window.append(x)
        self._sum += x
        self.value = self._sum / self.period if len(self._window) == self.period else None
        return self.value


class EMA(Indicator):
    """Exponential moving average (alpha = 2 / (period + 1)), seeded with the SMA."""

    def __init__(self, period: int) -> None:
        if period < 1:
            raise ValueError("period must be >= 1")
        self.period = period
        self.alpha = 2 / (period + 1)
        self._seed = SMA(period)

    def update(self, x: float) -> float | None:
        if self.value is None:
            self.value = self._seed.update(x)
        else:
            self.value += self.alpha * (x - self.value)
        return self.value


class _Wilder:
    """Wilder's smoothing (RMA): average of the first ``period`` values, then
    value += (x - value) / period."""

    def __init__(self, period: int) -> None:
        self.period = period
        self.value: float | None = None
        self._n = 0
        self._sum = 0.0

    def update(self, x: float) -> float | None:
        if self.value is not None:
            self.value += (x - self.value) / self.period
            return self.value
        self._n += 1
        self._sum += x
        if self._n == self.period:
            self.value = self._sum / self.period
        return self.value


class RSI(Indicator):
    """Relative Strength Index (0-100). Above 70 is often called overbought, below 30
    oversold."""

    def __init__(self, period: int = 14) -> None:
        self.period = period
        self._gain = _Wilder(period)
        self._loss = _Wilder(period)
        self._prev: float | None = None

    def update(self, x: float) -> float | None:
        if self._prev is not None:
            change = x - self._prev
            g, loss = self._gain.update(max(change, 0.0)), self._loss.update(max(-change, 0.0))
            if g is not None and loss is not None:
                self.value = 100.0 if loss == 0 else 100 - 100 / (1 + g / loss)
        self._prev = x
        return self.value


class MACD(Indicator):
    """Moving Average Convergence Divergence: ``value`` = fast EMA - slow EMA; ``signal`` =
    EMA of that; ``histogram`` = value - signal."""

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9) -> None:
        self._fast, self._slow, self._signal = EMA(fast), EMA(slow), EMA(signal)
        self.signal: float | None = None
        self.histogram: float | None = None

    def update(self, x: float) -> float | None:
        f, s = self._fast.update(x), self._slow.update(x)
        if f is None or s is None:
            return None
        self.value = f - s
        self.signal = self._signal.update(self.value)
        self.histogram = None if self.signal is None else self.value - self.signal
        return self.value

    @property
    def ready(self) -> bool:
        return self.signal is not None


class BollingerBands(Indicator):
    """SMA (``middle`` = ``value``) +/- ``k`` population standard deviations."""

    def __init__(self, period: int = 20, k: float = 2.0) -> None:
        self.period, self.k = period, k
        self._window: deque[float] = deque(maxlen=period)
        self.upper: float | None = None
        self.lower: float | None = None

    @property
    def middle(self) -> float | None:
        return self.value

    def update(self, x: float) -> float | None:
        self._window.append(x)
        if len(self._window) < self.period:
            return None
        mean = sum(self._window) / self.period
        sd = math.sqrt(sum((v - mean) ** 2 for v in self._window) / self.period)
        self.value, self.upper, self.lower = mean, mean + self.k * sd, mean - self.k * sd
        return self.value


class ATR(Indicator):
    """Average True Range: typical bar size including gaps (a volatility measure, often
    used to size stops)."""

    def __init__(self, period: int = 14) -> None:
        self._rma = _Wilder(period)
        self._prev_close: float | None = None

    def update(self, bar: BarLike) -> float | None:
        if self._prev_close is None:
            tr = bar.high - bar.low
        else:
            tr = max(bar.high, self._prev_close) - min(bar.low, self._prev_close)
        self._prev_close = bar.close
        self.value = self._rma.update(tr)
        return self.value


class VWAP(Indicator):
    """Volume-weighted average price since the last ``reset()`` (call it at each session
    start; bots usually reset daily)."""

    def __init__(self) -> None:
        self._pv = 0.0
        self._v = 0.0

    def reset(self) -> None:
        self._pv = self._v = 0.0
        self.value = None

    def update(self, bar: BarLike) -> float | None:
        typical = (bar.high + bar.low + bar.close) / 3
        self._pv += typical * bar.volume
        self._v += bar.volume
        if self._v > 0:
            self.value = self._pv / self._v
        return self.value


class Highest(Indicator):
    """Highest value of the last ``period``."""

    def __init__(self, period: int) -> None:
        self.period = period
        self._window: deque[float] = deque(maxlen=period)

    def update(self, x: float) -> float | None:
        self._window.append(x)
        self.value = max(self._window) if len(self._window) == self.period else None
        return self.value


class Lowest(Highest):
    """Lowest value of the last ``period``."""

    def update(self, x: float) -> float | None:
        self._window.append(x)
        self.value = min(self._window) if len(self._window) == self.period else None
        return self.value


class Stochastic(Indicator):
    """Stochastic oscillator: ``value`` = %K (where the close sits in the recent high-low
    range, 0-100), ``d`` = SMA of %K."""

    def __init__(self, k: int = 14, d: int = 3) -> None:
        self._hi, self._lo = Highest(k), Lowest(k)
        self._d = SMA(d)
        self.d: float | None = None

    def update(self, bar: BarLike) -> float | None:
        hi, lo = self._hi.update(bar.high), self._lo.update(bar.low)
        if hi is None or lo is None:
            return None
        self.value = 50.0 if hi == lo else (bar.close - lo) / (hi - lo) * 100
        self.d = self._d.update(self.value)
        return self.value


class ADX(Indicator):
    """Average Directional Index (0-100): trend strength regardless of direction. Also
    exposes ``plus_di`` and ``minus_di``."""

    def __init__(self, period: int = 14) -> None:
        self.period = period
        self._tr, self._pdm, self._mdm = _Wilder(period), _Wilder(period), _Wilder(period)
        self._dx = _Wilder(period)
        self._prev: tuple[float, float, float] | None = None
        self.plus_di: float | None = None
        self.minus_di: float | None = None

    def update(self, bar: BarLike) -> float | None:
        if self._prev is None:
            self._prev = (bar.high, bar.low, bar.close)
            return None
        ph, pl, pc = self._prev
        self._prev = (bar.high, bar.low, bar.close)
        up, down = bar.high - ph, pl - bar.low
        pdm = up if up > down and up > 0 else 0.0
        mdm = down if down > up and down > 0 else 0.0
        tr = max(bar.high, pc) - min(bar.low, pc)
        atr, p, m = self._tr.update(tr), self._pdm.update(pdm), self._mdm.update(mdm)
        if atr is None or p is None or m is None or atr == 0:
            return self.value
        self.plus_di, self.minus_di = 100 * p / atr, 100 * m / atr
        total = self.plus_di + self.minus_di
        dx = 0.0 if total == 0 else 100 * abs(self.plus_di - self.minus_di) / total
        self.value = self._dx.update(dx)
        return self.value


__all__ = [
    "ADX",
    "ATR",
    "EMA",
    "MACD",
    "RSI",
    "SMA",
    "VWAP",
    "BollingerBands",
    "Highest",
    "Indicator",
    "Lowest",
    "Stochastic",
]
