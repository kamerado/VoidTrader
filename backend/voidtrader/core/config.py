"""Settings, read from environment variables prefixed ``VT_`` (or a ``.env`` file)."""

from __future__ import annotations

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
