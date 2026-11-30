from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from voidtrader.core.money import (
    Money,
    decimal_to_str,
    is_multiple_of,
    normalize_decimal,
    round_to_increment,
    to_decimal,
)


def test_floats_are_rejected():
    with pytest.raises(TypeError):
        to_decimal(0.1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        to_decimal(True)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["abc", "NaN", "Infinity", ""])
def test_invalid_strings_rejected(bad):
    with pytest.raises(ValueError):
        to_decimal(bad)


def test_exactness():
    assert to_decimal("0.1") + to_decimal("0.2") == Decimal("0.3")


@pytest.mark.parametrize(
    ("value", "inc", "expected"),
    [
        ("190.034", "0.01", "190.03"),
        ("190.035", "0.01", "190.04"),  # banker's rounding: 3 is odd -> rounds to even 4
        ("190.025", "0.01", "190.02"),
        ("7", "0.25", "7.00"),
        ("7.13", "0.25", "7.25"),
        ("0.123456789", "0.00000001", "0.12345679"),
    ],
)
def test_round_to_increment(value, inc, expected):
    assert round_to_increment(value, inc) == Decimal(expected)


def test_is_multiple_of():
    assert is_multiple_of("190.05", "0.01")
    assert not is_multiple_of("190.055", "0.01")
    with pytest.raises(ValueError):
        is_multiple_of("1", "0")


@given(
    st.decimals(min_value=-(10**9), max_value=10**9, places=6, allow_nan=False),
    st.sampled_from(["0.01", "0.25", "0.0001", "1", "5"]),
)
def test_rounded_values_are_valid_ticks(value, inc):
    rounded = round_to_increment(value, inc)
    assert is_multiple_of(rounded, inc)
    assert abs(rounded - value) <= Decimal(inc) / 2


def test_normalize_decimal():
    assert str(normalize_decimal(Decimal("100.000"))) == "100"
    assert str(normalize_decimal(Decimal("0.0100"))) == "0.01"
    assert decimal_to_str(Decimal("0.000000010")) == "0.00000001"
    assert decimal_to_str(Decimal("1E+3")) == "1000"


def test_money_arithmetic():
    a, b = Money(Decimal("10.50"), "usd"), Money(Decimal("0.25"), "USD")
    assert a.currency == "USD"
    assert a + b == Money(Decimal("10.75"), "USD")
    assert a - b == Money(Decimal("10.25"), "USD")
    assert -a == Money(Decimal("-10.50"), "USD")
    assert a * 2 == Money(Decimal("21.00"), "USD")
    assert b < a
    assert str(Money(Decimal("1.2300"), "USD")) == "1.23 USD"
    assert Money(Decimal("1.005"), "USD").round(2).amount == Decimal("1.00")


def test_money_currency_mismatch():
    with pytest.raises(ValueError):
        Money(Decimal(1), "USD") + Money(Decimal(1), "EUR")
    with pytest.raises(ValueError):
        Money(Decimal(1), "U$D")
