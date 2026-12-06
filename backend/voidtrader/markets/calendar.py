"""US equity trading calendar (NYSE / Nasdaq rules), computed for any year.

Sessions (New York time):
    pre-market   04:00 - 09:30
    regular      09:30 - 16:00   (13:00 on early-close days)
    after-hours  16:00 - 20:00   (17:00 on early-close days)

Holidays follow NYSE Rule 7.2: New Year's Day (no Friday make-up when it falls on a
Saturday), MLK Day, Washington's Birthday, Good Friday, Memorial Day, Juneteenth (since
2022), Independence Day, Labor Day, Thanksgiving, Christmas. Saturday holidays are
observed on Friday, Sunday holidays on Monday. Early closes (13:00): July 3, the day after
Thanksgiving and Christmas Eve, when those are trading days.

Unscheduled closures (e.g. a national day of mourning) can't be computed; add them with
``VT_MARKET_EXTRA_CLOSURES`` (comma-separated dates).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from functools import lru_cache
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
PRE_OPEN, OPEN, CLOSE, POST_CLOSE = time(4), time(9, 30), time(16), time(20)
EARLY_CLOSE, EARLY_POST_CLOSE = time(13), time(17)

_extra_closures: frozenset[date] = frozenset()


def configure(extra_closures: Iterable[date]) -> None:
    """Register unscheduled market closures."""
    global _extra_closures
    _extra_closures = frozenset(extra_closures)
    holidays.cache_clear()


class SessionState(StrEnum):
    PRE = "pre"  # pre-market (extended hours)
    REGULAR = "regular"
    POST = "post"  # after-hours (extended hours)
    CLOSED = "closed"

    @property
    def extended(self) -> bool:
        return self in (SessionState.PRE, SessionState.POST)


# --------------------------------------------------------------------------- holiday rules


def _easter(year: int) -> date:
    """Western (Gregorian) Easter Sunday — anonymous Gregorian algorithm."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month = (h + m - 7 * n + 114) // 31
    day = (h + m - 7 * n + 114) % 31 + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th (1-based) ``weekday`` (Mon=0) of a month; n=-1 means the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    return (
        d - timedelta(days=1)
        if d.weekday() == 5
        else d + timedelta(days=1)
        if d.weekday() == 6
        else d
    )


@lru_cache(maxsize=64)
def holidays(year: int) -> dict[date, str]:
    out: dict[date, str] = {}
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # Saturday: no Friday make-up (it would be in the old year)
        out[_observed(new_year)] = "New Year's Day"
    out[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    out[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    out[_easter(year) - timedelta(days=2)] = "Good Friday"
    out[_nth_weekday(year, 5, 0, -1)] = "Memorial Day"
    if year >= 2022:
        out[_observed(date(year, 6, 19))] = "Juneteenth"
    out[_observed(date(year, 7, 4))] = "Independence Day"
    out[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    out[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    out[_observed(date(year, 12, 25))] = "Christmas Day"
    for d in _extra_closures:
        if d.year == year:
            out.setdefault(d, "Market closed")
    return out


def holiday_name(d: date) -> str | None:
    return holidays(d.year).get(d)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


def is_early_close(d: date) -> bool:
    if not is_trading_day(d):
        return False
    thanksgiving = _nth_weekday(d.year, 11, 3, 4)
    return d in (date(d.year, 7, 3), thanksgiving + timedelta(days=1), date(d.year, 12, 24))


# --------------------------------------------------------------------------- sessions


@dataclass(frozen=True, slots=True)
class TradingDay:
    date: date
    pre_open: datetime
    open: datetime
    close: datetime
    post_close: datetime
    early_close: bool


def trading_day(d: date) -> TradingDay | None:
    if not is_trading_day(d):
        return None
    early = is_early_close(d)

    def at(t: time) -> datetime:
        return datetime.combine(d, t, tzinfo=NEW_YORK)

    return TradingDay(
        d,
        at(PRE_OPEN),
        at(OPEN),
        at(EARLY_CLOSE if early else CLOSE),
        at(EARLY_POST_CLOSE if early else POST_CLOSE),
        early,
    )


def next_trading_day(d: date, include: bool = False) -> TradingDay:
    """The first trading day on or after (``include``) / strictly after ``d``."""
    day = d if include else d + timedelta(days=1)
    for _ in range(30):
        if (td := trading_day(day)) is not None:
            return td
        day += timedelta(days=1)
    raise RuntimeError(f"no trading day within 30 days of {d}")  # pragma: no cover


def previous_trading_day(d: date) -> TradingDay:
    """The last trading day strictly before ``d``."""
    day = d - timedelta(days=1)
    for _ in range(30):
        if (td := trading_day(day)) is not None:
            return td
        day -= timedelta(days=1)
    raise RuntimeError(f"no trading day within 30 days before {d}")  # pragma: no cover


def add_trading_days(d: date, n: int) -> TradingDay:
    """The ``n``-th trading day after ``d`` (n >= 1)."""
    td = next_trading_day(d)
    for _ in range(n - 1):
        td = next_trading_day(td.date)
    return td


@dataclass(frozen=True, slots=True)
class SessionInfo:
    state: SessionState
    #: The trading day the moment belongs to (None while closed).
    day: TradingDay | None
    #: Next regular-session open (now's if the market is already open).
    next_open: datetime
    #: Close of the current regular session, or of the next one.
    next_close: datetime
    #: Why the market is closed today, if it's a holiday.
    holiday: str | None


def session_at(ts: datetime) -> SessionInfo:
    local = ts.astimezone(NEW_YORK)
    today = trading_day(local.date())
    if today is not None and today.pre_open <= local < today.post_close:
        if local < today.open:
            state = SessionState.PRE
        elif local < today.close:
            state = SessionState.REGULAR
        else:
            state = SessionState.POST
        if local < today.close:
            return SessionInfo(state, today, today.open, today.close, None)
        nxt = next_trading_day(today.date)
        return SessionInfo(state, today, nxt.open, nxt.close, None)
    nxt = next_trading_day(local.date(), include=local.time() < PRE_OPEN)
    return SessionInfo(SessionState.CLOSED, None, nxt.open, nxt.close, holiday_name(local.date()))


def order_session_end(ts: datetime, extended_hours: bool) -> datetime:
    """When a DAY order placed at ``ts`` expires: the close of the session it can trade in
    (regular close, or the end of after-hours for extended-hours orders)."""
    local = ts.astimezone(NEW_YORK)

    def end(td: TradingDay) -> datetime:
        return td.post_close if extended_hours else td.close

    day = trading_day(local.date())
    if day is not None and local < end(day):
        return end(day).astimezone(ts.tzinfo)
    return end(next_trading_day(local.date())).astimezone(ts.tzinfo)
