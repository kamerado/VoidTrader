from datetime import UTC, date, datetime

import pytest

from voidtrader.markets import calendar as cal
from voidtrader.markets.calendar import SessionState, session_at

NY = cal.NEW_YORK


def ny(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=NY)


# Published NYSE holiday calendars.
NYSE_2025 = {
    date(2025, 1, 1),
    date(2025, 1, 20),
    date(2025, 2, 17),
    date(2025, 4, 18),
    date(2025, 5, 26),
    date(2025, 6, 19),
    date(2025, 7, 4),
    date(2025, 9, 1),
    date(2025, 11, 27),
    date(2025, 12, 25),
}
NYSE_2026 = {
    date(2026, 1, 1),
    date(2026, 1, 19),
    date(2026, 2, 16),
    date(2026, 4, 3),
    date(2026, 5, 25),
    date(2026, 6, 19),
    date(2026, 7, 3),
    date(2026, 9, 7),
    date(2026, 11, 26),
    date(2026, 12, 25),
}
NYSE_2027 = {
    date(2027, 1, 1),
    date(2027, 1, 18),
    date(2027, 2, 15),
    date(2027, 3, 26),
    date(2027, 5, 31),
    date(2027, 6, 18),
    date(2027, 7, 5),
    date(2027, 9, 6),
    date(2027, 11, 25),
    date(2027, 12, 24),
}


@pytest.mark.parametrize(
    ("year", "expected"), [(2025, NYSE_2025), (2026, NYSE_2026), (2027, NYSE_2027)]
)
def test_holidays_match_published_calendars(year, expected):
    assert set(cal.holidays(year)) == expected


def test_saturday_new_year_has_no_friday_makeup():
    # 2022-01-01 was a Saturday: NYSE stayed open on Friday 2021-12-31.
    assert date(2021, 12, 31) not in cal.holidays(2021)
    assert date(2022, 1, 1) not in cal.holidays(2022) and cal.is_trading_day(date(2021, 12, 31))


@pytest.mark.parametrize(
    ("d", "early"),
    [
        (date(2025, 7, 3), True),  # Thursday before Independence Day
        (date(2025, 11, 28), True),  # day after Thanksgiving
        (date(2025, 12, 24), True),
        (date(2026, 7, 2), False),  # July 3 2026 is the holiday itself
        (date(2026, 11, 27), True),
        (date(2026, 12, 24), True),
        (date(2027, 12, 23), False),  # Dec 24 2027 is the observed Christmas holiday
    ],
)
def test_early_closes(d, early):
    assert cal.is_early_close(d) is early


@pytest.mark.parametrize(
    ("ts", "state"),
    [
        (ny(2026, 12, 1, 3, 59), SessionState.CLOSED),
        (ny(2026, 12, 1, 4, 0), SessionState.PRE),
        (ny(2026, 12, 1, 9, 30), SessionState.REGULAR),
        (ny(2026, 12, 1, 15, 59), SessionState.REGULAR),
        (ny(2026, 12, 1, 16, 0), SessionState.POST),
        (ny(2026, 12, 1, 20, 0), SessionState.CLOSED),
        (ny(2026, 11, 27, 13, 30), SessionState.POST),  # early close at 13:00
        (ny(2026, 11, 27, 17, 0), SessionState.CLOSED),
        (ny(2026, 11, 26, 12, 0), SessionState.CLOSED),  # Thanksgiving
        (ny(2026, 12, 5, 12, 0), SessionState.CLOSED),  # Saturday
    ],
)
def test_session_states(ts, state):
    assert session_at(ts).state is state


def test_session_info_next_open_and_close():
    # Friday after the close → next open is Monday 09:30.
    info = session_at(ny(2026, 12, 4, 17, 0))
    assert info.state is SessionState.POST
    assert info.next_open == ny(2026, 12, 7, 9, 30) and info.next_close == ny(2026, 12, 7, 16)
    # Thanksgiving: closed with a reason, opens Friday (early close day).
    info = session_at(ny(2026, 11, 26, 10, 0))
    assert info.holiday == "Thanksgiving Day"
    assert info.next_open == ny(2026, 11, 27, 9, 30) and info.next_close == ny(2026, 11, 27, 13)
    # During regular hours: today's open and close.
    info = session_at(datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
    assert info.next_close == ny(2026, 12, 1, 16)


@pytest.mark.parametrize(
    ("ts", "extended", "expires"),
    [
        (ny(2026, 12, 1, 10), False, ny(2026, 12, 1, 16)),
        (ny(2026, 12, 1, 10), True, ny(2026, 12, 1, 20)),
        (ny(2026, 12, 1, 17), False, ny(2026, 12, 2, 16)),  # after the close → next day
        (ny(2026, 12, 1, 17), True, ny(2026, 12, 1, 20)),  # still in after-hours
        (ny(2026, 11, 25, 18), False, ny(2026, 11, 27, 13)),  # skips Thanksgiving, early close
        (ny(2026, 12, 4, 21), False, ny(2026, 12, 7, 16)),  # weekend
    ],
)
def test_day_order_expiry(ts, extended, expires):
    assert cal.order_session_end(ts, extended) == expires


def test_extra_closures():
    try:
        cal.configure([date(2026, 12, 2)])
        assert cal.holiday_name(date(2026, 12, 2)) == "Market closed"
        assert session_at(ny(2026, 12, 2, 11)).state is SessionState.CLOSED
    finally:
        cal.configure([])
    assert cal.is_trading_day(date(2026, 12, 2))
