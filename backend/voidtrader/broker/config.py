from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from voidtrader.broker.fees import FeeSchedule
from voidtrader.broker.margin import MarginRules
from voidtrader.core.config import Settings
from voidtrader.core.money import to_decimal
from voidtrader.marketdata.types import parse_ts


@dataclass(frozen=True, slots=True)
class BrokerConfig:
    fees: FeeSchedule = field(default_factory=FeeSchedule)
    starting_balance: Decimal = Decimal(100_000)
    max_quote_age: float = 60.0
    max_spread_pct: Decimal = Decimal(5)
    market_buffer_pct: Decimal = Decimal(2)
    market_timeout: float = 10.0
    fill_model: str = "size_limited"
    collar_pct: Decimal = Decimal(10)
    margin: MarginRules = field(default_factory=MarginRules)

    @classmethod
    def from_settings(cls, s: Settings) -> BrokerConfig:
        return cls(
            fees=FeeSchedule(
                crypto_taker_bps=s.broker_crypto_taker_bps,
                crypto_maker_bps=s.broker_crypto_maker_bps,
                equity_per_share=s.broker_equity_per_share,
                equity_min=s.broker_equity_min_commission,
                sec_fee_per_million=s.broker_sec_fee_per_million,
                taf_per_share=s.broker_taf_per_share,
                taf_max=s.broker_taf_max,
            ),
            starting_balance=s.broker_starting_balance,
            max_quote_age=s.broker_max_quote_age,
            max_spread_pct=s.broker_max_spread_pct,
            market_buffer_pct=s.broker_market_buffer_pct,
            market_timeout=s.broker_market_timeout,
            fill_model=s.broker_fill_model,
            collar_pct=s.broker_collar_pct,
            margin=MarginRules(
                initial_pct=s.broker_margin_initial_pct,
                maint_long_pct=s.broker_margin_maint_long_pct,
                maint_short_pct=s.broker_margin_maint_short_pct,
                min_equity=s.broker_margin_min_equity,
                day_trading=s.broker_day_trading_rules,
                pdt_min_equity=s.broker_pdt_min_equity,
                margin_rate=s.broker_margin_rate,
                borrow_rate_etb=s.broker_borrow_rate_etb,
                borrow_rate_htb=s.broker_borrow_rate_htb,
                maint_call_days=s.broker_maint_call_days,
                regt_call_days=s.broker_regt_call_days,
                liquidation_pct=s.broker_liquidation_pct,
            ),
        )


@dataclass(frozen=True, slots=True)
class QuoteView:
    """The parts of an L1 snapshot the broker needs."""

    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None
    quote_ts: datetime | None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> QuoteView:
        def dec(key: str) -> Decimal | None:
            v = d.get(key)
            if v in (None, ""):
                return None
            x = to_decimal(v)
            return x if x > 0 else None  # zero = no quote on that side

        ts = d.get("quote_ts")
        return cls(dec("bid"), dec("ask"), dec("last"), parse_ts(ts) if ts else None)

    def age(self, now: datetime) -> float | None:
        return None if self.quote_ts is None else (now - self.quote_ts).total_seconds()

    def spread_pct(self) -> Decimal | None:
        if self.bid is None or self.ask is None or self.bid <= 0 or self.ask < self.bid:
            return None
        mid = (self.bid + self.ask) / 2
        return (self.ask - self.bid) / mid * 100

    def problem_for_market_order(self, now: datetime, cfg: BrokerConfig) -> str | None:
        """Why a market order can't be trusted to fill sensibly right now, if at all."""
        if self.bid is None or self.ask is None:
            return "no two-sided quote available"
        age = self.age(now)
        if age is None or age > cfg.max_quote_age:
            return (
                f"quote is stale ({int(age)}s old); the market may be closed — use a limit order"
                if age is not None
                else "quote has no timestamp"
            )
        spread = self.spread_pct()
        if spread is None:
            return "quote is crossed or invalid"
        if spread > cfg.max_spread_pct:
            return (
                f"spread is {spread:.1f}% (bid {self.bid} / ask {self.ask}); a market order "
                "would fill at a bad price — use a limit order"
            )
        return None
