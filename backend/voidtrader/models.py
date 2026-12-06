"""Imports every ORM model so ``Base.metadata`` is complete (used by Alembic and tests)."""

from voidtrader.backtest.models import BacktestRun, StrategyCode
from voidtrader.bots.models import Bot, BotLog, BotOrder, BotPlot
from voidtrader.broker.models import (
    Account,
    EquitySnapshot,
    Fill,
    LedgerBalance,
    LedgerEntry,
    Order,
    OrderEvent,
    Position,
    PositionLot,
)
from voidtrader.corporate.models import CorporateAction, CorporateActionEntry
from voidtrader.db import Base
from voidtrader.marketdata.store import BarCoverage, BarRow
from voidtrader.refdata.models import Exchange, Instrument
from voidtrader.watchlists.models import Watchlist, WatchlistItem

__all__ = [
    "Account",
    "BacktestRun",
    "BarCoverage",
    "BarRow",
    "Base",
    "Bot",
    "BotLog",
    "BotOrder",
    "BotPlot",
    "CorporateAction",
    "CorporateActionEntry",
    "EquitySnapshot",
    "Exchange",
    "Fill",
    "Instrument",
    "LedgerBalance",
    "LedgerEntry",
    "Order",
    "OrderEvent",
    "Position",
    "PositionLot",
    "StrategyCode",
    "Watchlist",
    "WatchlistItem",
]
