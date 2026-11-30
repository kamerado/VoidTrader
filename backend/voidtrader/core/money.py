"""Exact decimal arithmetic for prices, quantities and money.

Rule: floats never enter the system. Binary floating point cannot represent 0.1 exactly,
which produces rounding drift in balances and P&L. Every price, quantity and amount is a
``decimal.Decimal``; ``to_decimal`` refuses floats so mistakes fail loudly.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Self

type DecimalLike = Decimal | int | str

ZERO = Decimal(0)


def to_decimal(value: DecimalLike) -> Decimal:
    """Convert ``value`` to a finite Decimal. Floats are rejected on purpose."""
    if isinstance(value, bool):
        raise TypeError("bool is not a numeric value")
    if isinstance(value, float):
        raise TypeError("floats are not allowed for prices/money; pass a str or Decimal")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int | str):
        try:
            result = Decimal(value.strip() if isinstance(value, str) else value)
        except InvalidOperation as exc:
            raise ValueError(f"not a valid decimal: {value!r}") from exc
    else:
        raise TypeError(f"cannot convert {type(value).__name__} to Decimal")
    if not result.is_finite():
        raise ValueError(f"decimal must be finite, got {value!r}")
    return result


def normalize_decimal(value: Decimal) -> Decimal:
    """Strip trailing zeros without switching to exponent form (100 stays 100, 0.0100 -> 0.01)."""
    if value == value.to_integral_value():
        return value.quantize(Decimal(1))
    return value.normalize()


def decimal_to_str(value: Decimal) -> str:
    """Plain (never scientific) string without trailing zeros: 1E-8 -> '0.00000001'."""
    return format(normalize_decimal(value), "f")


def round_to_increment(
    value: DecimalLike, increment: DecimalLike, rounding: str = ROUND_HALF_EVEN
) -> Decimal:
    """Round ``value`` to the nearest multiple of ``increment`` (e.g. a tick size or lot size)."""
    v, inc = to_decimal(value), to_decimal(increment)
    if inc <= 0:
        raise ValueError("increment must be positive")
    units = (v / inc).to_integral_value(rounding=rounding)
    return (units * inc).quantize(inc)


def is_multiple_of(value: DecimalLike, increment: DecimalLike) -> bool:
    """True if ``value`` is an exact multiple of ``increment`` (valid tick/lot)."""
    v, inc = to_decimal(value), to_decimal(increment)
    if inc <= 0:
        raise ValueError("increment must be positive")
    return v % inc == 0


@dataclass(frozen=True, slots=True)
class Money:
    """An amount in a specific currency. Arithmetic across currencies is an error."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", to_decimal(self.amount))
        code = self.currency
        if not (isinstance(code, str) and 2 <= len(code) <= 10 and code.isalnum()):
            raise ValueError(f"invalid currency code: {code!r}")
        object.__setattr__(self, "currency", code.upper())

    @classmethod
    def zero(cls, currency: str) -> Self:
        return cls(ZERO, currency)

    def _check(self, other: object) -> Money:
        if not isinstance(other, Money):
            raise TypeError(f"expected Money, got {type(other).__name__}")
        if other.currency != self.currency:
            raise ValueError(f"currency mismatch: {self.currency} vs {other.currency}")
        return other

    def __add__(self, other: Money) -> Money:
        return Money(self.amount + self._check(other).amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        return Money(self.amount - self._check(other).amount, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __mul__(self, factor: DecimalLike) -> Money:
        if isinstance(factor, Money):
            raise TypeError("cannot multiply Money by Money")
        return Money(self.amount * to_decimal(factor), self.currency)

    __rmul__ = __mul__

    def __lt__(self, other: Money) -> bool:
        return self.amount < self._check(other).amount

    def __le__(self, other: Money) -> bool:
        return self.amount <= self._check(other).amount

    def __gt__(self, other: Money) -> bool:
        return self.amount > self._check(other).amount

    def __ge__(self, other: Money) -> bool:
        return self.amount >= self._check(other).amount

    def round(self, places: int = 2) -> Money:
        return Money(
            self.amount.quantize(Decimal(1).scaleb(-places), ROUND_HALF_EVEN), self.currency
        )

    def __str__(self) -> str:
        return f"{decimal_to_str(self.amount)} {self.currency}"
