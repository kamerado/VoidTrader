"""Commission models. Defaults mirror common retail pricing:
US stocks/ETFs commission-free; crypto charged as a % of notional (maker cheaper than taker)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from voidtrader.broker.models import Liquidity
from voidtrader.refdata.models import AssetClass

BPS = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    crypto_taker_bps: Decimal = Decimal(60)  # 0.60%
    crypto_maker_bps: Decimal = Decimal(40)  # 0.40%
    equity_per_share: Decimal = Decimal(0)
    equity_min: Decimal = Decimal(0)

    def rate(self, asset_class: AssetClass, liquidity: Liquidity) -> Decimal:
        """Percentage-of-notional rate (0 for per-share schedules)."""
        if asset_class is AssetClass.CRYPTO:
            bps = self.crypto_taker_bps if liquidity is Liquidity.TAKER else self.crypto_maker_bps
            return bps * BPS
        return Decimal(0)

    def commission(
        self, asset_class: AssetClass, notional: Decimal, qty: Decimal, liquidity: Liquidity
    ) -> Decimal:
        if asset_class is AssetClass.CRYPTO:
            fee = notional * self.rate(asset_class, liquidity)
        else:
            fee = qty * self.equity_per_share
            if fee > 0:
                fee = max(fee, self.equity_min)
                fee = min(fee, notional * Decimal("0.01"))  # common 1%-of-trade cap
        # Rounded to the nearest cent (halves up); the UI estimate uses the same rule.
        return fee.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
