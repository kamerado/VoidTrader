"""Limits the platform enforces on a live bot, whatever its code does.

Pre-trade checks run on every order before it reaches the broker; a failed check rejects
the order (the bot sees a rejection, as from the broker). Loss limits are watched while the
bot runs; hitting one stops the bot and closes its positions. All of them can be switched
off (None), but a bot on its own for a week should have some.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any

#: Rejections in a row after which the bot is stopped: its logic is probably broken.
MAX_CONSECUTIVE_REJECTIONS = 10


class GuardrailError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Guardrails:
    #: Largest single order, in account currency (quantity times price).
    max_order_value: float | None = None
    #: Largest position in one instrument, as % of equity, after the order fills.
    max_position_pct: float | None = None
    #: Orders the bot may send per trading day (New York midnight to midnight).
    max_orders_per_day: int | None = 200
    #: Stop and close positions if today's P&L falls below -X% of the day's starting equity.
    max_daily_loss_pct: float | None = 5.0
    #: Stop and close positions if P&L falls X% (of capital) below its best level so far.
    max_drawdown_pct: float | None = 25.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> Guardrails:
        raw = dict(raw or {})
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise GuardrailError(f"unknown guardrail(s): {', '.join(sorted(unknown))}")
        out: dict[str, Any] = {}
        for name, value in raw.items():
            if value is None or value == "":
                out[name] = None
                continue
            try:
                num = int(value) if name == "max_orders_per_day" else float(value)
            except (TypeError, ValueError):
                raise GuardrailError(f"{name} must be a number") from None
            if num <= 0:
                raise GuardrailError(f"{name} must be positive (or empty to switch it off)")
            if name.endswith("_pct") and num > 100 and name != "max_position_pct":
                raise GuardrailError(f"{name} is a percentage (at most 100)")
            out[name] = num
        return cls(**out)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_order(
    g: Guardrails,
    *,
    notional: float | None,
    position_after: float | None,
    equity: float,
    orders_today: int,
) -> str | None:
    """Why a new order breaks a limit (None: it doesn't).

    ``notional`` is the order's value at the reference price; ``position_after`` the value
    of the instrument's position if the order filled completely (absolute). Either may be
    None when there is no price to judge by — then that check is skipped.
    """
    if g.max_orders_per_day is not None and orders_today >= g.max_orders_per_day:
        return f"daily order limit reached ({g.max_orders_per_day} orders)"
    if g.max_order_value is not None and notional is not None and notional > g.max_order_value:
        return f"order value {notional:,.2f} is over the limit of {g.max_order_value:,.2f}"
    if (
        g.max_position_pct is not None
        and position_after is not None
        and equity > 0
        and position_after / equity * 100 > g.max_position_pct
    ):
        pct = position_after / equity * 100
        return f"the position would be {pct:.1f}% of equity (limit {g.max_position_pct:g}%)"
    return None


def check_losses(
    g: Guardrails,
    *,
    day_pnl: float | None,
    day_start_equity: float | None,
    pnl: float,
    peak_pnl: float,
    capital: float,
) -> str | None:
    """Why the bot must stop on losses (None: it may carry on)."""
    if (
        g.max_daily_loss_pct is not None
        and day_pnl is not None
        and day_start_equity
        and day_start_equity > 0
        and day_pnl < 0
        and -day_pnl / day_start_equity * 100 >= g.max_daily_loss_pct
    ):
        pct = -day_pnl / day_start_equity * 100
        return f"daily loss limit hit: down {pct:.2f}% today (limit {g.max_daily_loss_pct:g}%)"
    if g.max_drawdown_pct is not None and capital > 0:
        dd = (peak_pnl - pnl) / capital * 100
        if dd >= g.max_drawdown_pct:
            limit = f"{g.max_drawdown_pct:g}%"
            return f"drawdown limit hit: {dd:.2f}% below the best level (limit {limit})"
    return None
