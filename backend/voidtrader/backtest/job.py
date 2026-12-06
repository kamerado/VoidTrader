"""Entry point of a backtest worker process: ``python -m voidtrader.backtest.job <run id>``.

Started by the API's ``BacktestRunner``; reads the run from the database, executes it and
records the outcome there. An optimisation spreads its backtests over
``optimize_workers`` child processes. Exit code 0 even when the strategy fails (that is a
normal outcome, stored with the run); non-zero only if the job itself broke.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from voidtrader.backtest.runner import execute_run
from voidtrader.core.config import get_settings
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata.sources import build_registry
from voidtrader.markets import calendar


async def main(run_id: str) -> int:
    settings = get_settings()
    calendar.configure(settings.extra_closure_dates)
    engine = make_engine(settings.database_url)
    registry = build_registry(settings)
    try:
        await execute_run(
            make_sessionmaker(engine), settings, registry, run_id, workers=settings.optimize_workers
        )
    finally:
        await registry.aclose()
        await engine.dispose()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if len(sys.argv) != 2:
        print("usage: python -m voidtrader.backtest.job <run id>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(asyncio.run(main(sys.argv[1])))
