"""Settings, read from environment variables prefixed ``VT_`` (or a ``.env`` file)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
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

    # Users and sign-in
    #: The primary admin, created on first start. With no password set, a random one is
    #: printed to the log once; change it with ``voidtrader users set-password``.
    admin_username: str = "admin"
    admin_password: SecretStr | None = None
    #: Accept VT_API_KEY (as the primary admin) on the API. Turn off on a public server
    #: once you sign in with a password.
    allow_api_key_auth: bool = True
    #: Session cookies only over HTTPS. Default: on in prod.
    cookie_secure: bool | None = None
    #: Header your proxy puts the visitor's address in, e.g. "CF-Connecting-IP" behind
    #: Cloudflare. Empty: the connecting address (after X-Forwarded-For handling).
    client_ip_header: str = ""
    #: The site's public address, e.g. "https://demo.example.com". When set, requests that
    #: change something (and stream connections) must come from a page on it.
    public_origin: str = ""
    #: Interactive API docs at /api/v1/docs.
    docs_enabled: bool = True
    #: API requests per user per minute (and per address for sign-in pages, divided by 60).
    rate_limit_per_minute: int = 600
    #: Live-data stream connections per user at once.
    ws_max_per_user: int = 4
    #: Local files: cached historical bars for backtests (data/bars/...), reports.
    data_dir: Path = Path("data")
    #: Backtests from the UI run in their own process ("process"); "inline" is for tests.
    backtest_isolation: Literal["process", "inline"] = "process"
    #: How many backtests may run at the same time (each uses one CPU core).
    backtest_max_concurrent: int = 2
    #: Worker processes an optimisation spreads its backtests over (each uses one core;
    #: 1 = run them one after another in the job's own process).
    optimize_workers: int = 4

    # Live bots (the `voidtrader bots` supervisor)
    #: How many bots may run at the same time.
    bots_max_running: int = 10
    #: Memory (address space) each bot process may use, in MB; 0 = no limit.
    bot_memory_mb: int = 1024
    #: A handler (on_bar, on_fill, ...) that runs longer than this many seconds stops the bot.
    bot_handler_timeout: float = 30.0
    #: When the supervisor runs as root, bot processes run as this (unprivileged) user.
    bot_user: str = "vtbot"

    # Market data — crypto (Coinbase, public, no key)
    coinbase_ws_url: str = "wss://ws-feed.exchange.coinbase.com"
    coinbase_rest_url: str = "https://api.exchange.coinbase.com"
    # Market data — US stocks (Alpaca; free account at alpaca.markets). Unset = stocks off.
    alpaca_key_id: SecretStr | None = None
    alpaca_secret_key: SecretStr | None = None
    alpaca_feed: Literal["iex", "sip"] = "iex"
    #: History (backtests, charts, bot warm-up). "sip" works on the free plan for data older
    #: than 15 minutes: the whole market's bars back to 2016 instead of IEX's from mid-2020.
    alpaca_history_feed: Literal["iex", "sip"] = "sip"
    alpaca_stream_url: str = "wss://stream.data.alpaca.markets/v2"
    alpaca_data_url: str = "https://data.alpaca.markets"
    #: Trading API (paper), used read-only for asset flags (shortable, marginable, ...).
    alpaca_trading_url: str = "https://paper-api.alpaca.markets"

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
    # Margin accounts (Reg-T / FINRA Rule 4210). Percentages of position value.
    broker_margin_initial_pct: Decimal = Decimal(50)  # Reg-T: buy $2 of stock per $1
    broker_margin_maint_long_pct: Decimal = Decimal(25)
    broker_margin_maint_short_pct: Decimal = Decimal(30)
    #: FINRA minimum equity to borrow at all; below it a margin account acts like cash.
    broker_margin_min_equity: Decimal = Decimal(2000)
    #: Day-trading rules. "intraday": FINRA's 2026 intraday margin standard (intraday
    #: positions only need maintenance margin, ~4x); "pdt": the old pattern-day-trader rule
    #: (4x only with $25,000+, else at most 3 day trades in 5 days), which brokers may keep
    #: until 2027-10-20; "none": Reg-T 2x only.
    broker_day_trading_rules: Literal["intraday", "pdt", "none"] = "intraday"
    broker_pdt_min_equity: Decimal = Decimal(25_000)
    #: Annual rates, in percent. Interest accrues daily on borrowed cash (rate / 360).
    broker_margin_rate: Decimal = Decimal(7)
    #: Stock borrow fees for short positions: easy- and hard-to-borrow (real HTB rates vary
    #: per stock and day, from a few % to over 100%).
    broker_borrow_rate_etb: Decimal = Decimal("0.3")
    broker_borrow_rate_htb: Decimal = Decimal(15)
    #: Business days to meet a margin call before positions are sold for you.
    broker_maint_call_days: int = 2
    broker_regt_call_days: int = 3
    #: Sold out immediately (no grace period) if equity drops below this % of the
    #: maintenance requirement.
    broker_liquidation_pct: Decimal = Decimal(75)
    #: Apply splits, dividends, symbol changes, mergers and delistings to accounts
    #: (announcements from Alpaca's corporate actions API).
    broker_corporate_actions: bool = True
    #: Unscheduled US market closures, e.g. a national day of mourning: "2025-01-09,2026-..."
    market_extra_closures: str = ""

    @property
    def secure_cookies(self) -> bool:
        return self.env == "prod" if self.cookie_secure is None else self.cookie_secure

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
        pw = self.admin_password.get_secret_value() if self.admin_password else ""
        if self.env == "prod" and pw and len(pw) < 12:
            raise ValueError("VT_ADMIN_PASSWORD must be at least 12 characters in prod")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # api_key comes from the environment
