"""Settings, read from environment variables prefixed ``VT_`` (or a ``.env`` file)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_KEY = "change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VT_", env_file=(".env", "../.env"), extra="ignore"
    )

    env: Literal["dev", "prod", "test"] = "dev"
    api_key: SecretStr
    database_url: str = "postgresql+asyncpg://voidtrader:voidtrader@localhost:5432/voidtrader"
    # Set to an empty string to disable Redis (e.g. tests).
    redis_url: str = "redis://localhost:6379/0"
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8080"]

    # Market data — crypto (Coinbase, public, no key)
    coinbase_ws_url: str = "wss://ws-feed.exchange.coinbase.com"
    coinbase_rest_url: str = "https://api.exchange.coinbase.com"
    # Market data — US stocks (Alpaca; free account at alpaca.markets). Unset = stocks off.
    alpaca_key_id: SecretStr | None = None
    alpaca_secret_key: SecretStr | None = None
    alpaca_feed: Literal["iex", "sip"] = "iex"
    alpaca_stream_url: str = "wss://stream.data.alpaca.markets/v2"
    alpaca_data_url: str = "https://data.alpaca.markets"

    # Simulated broker
    broker_starting_balance: Decimal = Decimal(100_000)
    #: Market orders need a quote at most this old (seconds). Older = market closed/stale.
    broker_max_quote_age: float = 60.0
    #: Market orders are refused when the bid/ask spread exceeds this % of mid — e.g. the
    #: free IEX feed after the close. Use a limit order instead.
    broker_max_spread_pct: Decimal = Decimal(5)
    #: Extra % of the ask reserved from buying power while a market/stop buy is working.
    broker_market_buffer_pct: Decimal = Decimal(2)
    #: A market order that can't fill within this many seconds (no data) is rejected.
    broker_market_timeout: float = 10.0
    broker_crypto_taker_bps: Decimal = Decimal(60)
    broker_crypto_maker_bps: Decimal = Decimal(40)
    broker_equity_per_share: Decimal = Decimal(0)
    broker_equity_min_commission: Decimal = Decimal(0)
    #: Regulatory fees on stock SALES (verify current rates; they change yearly).
    #: SEC Section 31 fee per $1,000,000 sold, and FINRA TAF per share (capped per trade).
    broker_sec_fee_per_million: Decimal = Decimal(0)
    broker_taf_per_share: Decimal = Decimal("0.000166")
    broker_taf_max: Decimal = Decimal("8.30")
    #: "size_limited": fills are capped by the size shown at the bid/ask (or the size of the
    #: trade that crossed a resting order), so large orders fill in pieces. "full": always fill
    #: everything at once (optimistic, like most paper platforms).
    broker_fill_model: Literal["size_limited", "full"] = "size_limited"
    #: Fat-finger guard: refuse limit orders priced more than this % through the market.
    broker_collar_pct: Decimal = Decimal(10)
    #: Unscheduled US market closures, e.g. a national day of mourning: "2025-01-09,2026-..."
    market_extra_closures: str = ""

    @property
    def extra_closure_dates(self) -> list[date]:
        return [
            date.fromisoformat(d.strip())
            for d in self.market_extra_closures.split(",")
            if d.strip()
        ]

    @model_validator(mode="after")
    def _check_api_key(self) -> Settings:
        key = self.api_key.get_secret_value()
        if self.env == "prod" and (key == PLACEHOLDER_KEY or len(key) < 24):
            raise ValueError("VT_API_KEY must be set to a strong random value in prod")
        if not key:
            raise ValueError("VT_API_KEY must not be empty")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # api_key comes from the environment
