"""Provider registry: which source serves which exchange."""

from __future__ import annotations

from voidtrader.core.config import Settings
from voidtrader.marketdata.sources.alpaca import AlpacaSource
from voidtrader.marketdata.sources.base import MarketDataSource, SourceUnavailable
from voidtrader.marketdata.sources.coinbase import CoinbaseSource

__all__ = ["MarketDataSource", "SourceRegistry", "SourceUnavailable", "build_registry"]


class SourceRegistry:
    def __init__(self, sources: list[MarketDataSource], disabled: dict[str, str] | None = None):
        self.sources = {s.name: s for s in sources}
        #: source name -> why it's off (shown in the UI)
        self.disabled = disabled or {}
        self._by_exchange = {ex: s for s in sources for ex in s.exchanges}

    def for_exchange(self, exchange_code: str) -> MarketDataSource | None:
        return self._by_exchange.get(exchange_code)

    async def aclose(self) -> None:
        for s in self.sources.values():
            await s.aclose()


def build_registry(settings: Settings) -> SourceRegistry:
    sources: list[MarketDataSource] = [
        CoinbaseSource(ws_url=settings.coinbase_ws_url, rest_url=settings.coinbase_rest_url)
    ]
    disabled: dict[str, str] = {}
    key = settings.alpaca_key_id.get_secret_value() if settings.alpaca_key_id else ""
    secret = settings.alpaca_secret_key.get_secret_value() if settings.alpaca_secret_key else ""
    if key and secret:
        sources.append(
            AlpacaSource(
                key,
                secret,
                feed=settings.alpaca_feed,
                history_feed=settings.alpaca_history_feed,
                stream_url=settings.alpaca_stream_url,
                data_url=settings.alpaca_data_url,
            )
        )
    else:
        disabled["alpaca"] = "US stock data needs VT_ALPACA_KEY_ID and VT_ALPACA_SECRET_KEY"
    return SourceRegistry(sources, disabled)
