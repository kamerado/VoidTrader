"""Command line: ``voidtrader seed``, ``voidtrader assets`` and ``voidtrader marketdata``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from voidtrader.core.config import get_settings
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.refdata.seed import Source, seed
from voidtrader.refdata.service import count_instruments


async def _seed(source: Source, if_empty: bool) -> int:
    from datetime import UTC, datetime

    from voidtrader.broker.accounts import ensure_default_account
    from voidtrader.watchlists.service import ensure_default_watchlist

    settings = get_settings()

    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            if if_empty and await count_instruments(session) > 0:
                print("instruments already present; skipping seed")
                await ensure_default_watchlist(session)
                await ensure_default_account(
                    session, settings.broker_starting_balance, datetime.now(UTC)
                )
                return 0
            report = await seed(session, source)
            await ensure_default_watchlist(session)
            await ensure_default_account(
                session, settings.broker_starting_balance, datetime.now(UTC)
            )
    finally:
        await engine.dispose()
    print(
        f"seeded from {', '.join(report.sources)}: {report.inserted} inserted, "
        f"{report.updated} updated, {report.deactivated} deactivated"
    )
    for err in report.errors:
        print(f"  warning: {err}", file=sys.stderr)
    return 0


async def _assets() -> int:
    from voidtrader.refdata.alpaca_assets import sync_alpaca_assets

    settings = get_settings()
    if not settings.alpaca_key_id:
        print("no Alpaca keys: keeping default borrow/margin flags")
        return 0
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            changed = await sync_alpaca_assets(session, settings)
    except Exception as exc:  # network trouble shouldn't stop the container
        print(f"  warning: asset flags not updated: {exc}", file=sys.stderr)
        return 0
    finally:
        await engine.dispose()
    print(f"asset flags (shortable / easy to borrow / marginable): {changed} updated")
    return 0


async def _corporate_actions() -> int:
    from voidtrader.core.clock import LiveClock
    from voidtrader.corporate.alpaca import AlpacaActionSource
    from voidtrader.corporate.desk import CorporateActionDesk

    settings = get_settings()
    if not settings.alpaca_key_id:
        print("no Alpaca keys: corporate actions need them", file=sys.stderr)
        return 1
    engine = make_engine(settings.database_url)
    source = AlpacaActionSource(settings)
    try:
        desk = CorporateActionDesk(
            make_sessionmaker(engine), None, LiveClock(), source, lambda _iid: None
        )
        added = await desk.sync()
    finally:
        await source.aclose()
        await engine.dispose()
    print(f"corporate actions: {added} new announcements (the market-data worker applies them)")
    return 0


async def _marketdata() -> int:
    from redis.asyncio import Redis

    from voidtrader.broker.config import BrokerConfig
    from voidtrader.corporate.alpaca import AlpacaActionSource
    from voidtrader.marketdata.sources import build_registry
    from voidtrader.marketdata.worker import MarketDataWorker
    from voidtrader.markets import calendar

    settings = get_settings()
    calendar.configure(settings.extra_closure_dates)
    if not settings.redis_url:
        print("VT_REDIS_URL is required for the market-data worker", file=sys.stderr)
        return 2
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    registry = build_registry(settings)
    try:
        worker = MarketDataWorker(make_sessionmaker(engine), redis, registry)
        worker.attach_exchange(BrokerConfig.from_settings(settings))  # simulated fills
        if settings.broker_corporate_actions:
            source = AlpacaActionSource(settings) if settings.alpaca_key_id else None
            worker.attach_corporate_actions(source)
        await worker.run()
    finally:
        await registry.aclose()
        await redis.aclose()
        await engine.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="voidtrader")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="load exchanges and instruments")
    p_seed.add_argument("--source", choices=["live", "fixture", "auto"], default="auto")
    p_seed.add_argument("--if-empty", action="store_true", help="only seed an empty database")

    sub.add_parser("marketdata", help="run the market-data ingest worker")
    sub.add_parser("assets", help="refresh stock borrow/margin flags from Alpaca")
    sub.add_parser(
        "corporate-actions", help="fetch split/dividend/merger announcements from Alpaca"
    )

    args = parser.parse_args(argv)
    if args.command == "seed":
        return asyncio.run(_seed(args.source, args.if_empty))
    if args.command == "assets":
        return asyncio.run(_assets())
    if args.command == "corporate-actions":
        return asyncio.run(_corporate_actions())
    if args.command == "marketdata":
        try:
            return asyncio.run(_marketdata())
        except KeyboardInterrupt:
            return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
