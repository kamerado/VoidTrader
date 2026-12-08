"""Command line: ``voidtrader seed``, ``assets``, ``marketdata``, ``backtest`` …"""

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


async def _users(args: argparse.Namespace) -> int:
    """``voidtrader users bootstrap|set-password|list|signup``."""
    import getpass
    import os
    from datetime import UTC, datetime

    from voidtrader.auth import passwords
    from voidtrader.auth import service as auth

    settings = get_settings()
    now = datetime.now(UTC)
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            if args.users_cmd == "bootstrap":
                pw = settings.admin_password.get_secret_value() if settings.admin_password else None
                user, generated = await auth.ensure_primary_admin(
                    session, settings.admin_username, pw, now, generate_password=True
                )
                await auth.claim_orphans(session, user)
                await session.commit()
                if generated:
                    bar = "=" * 64
                    print(
                        f"{bar}\nCreated the admin user {user.username!r} with password:\n\n"
                        f"    {generated}\n\nSign in and change it (Profile), or run\n"
                        f"    voidtrader users set-password {user.username}\n{bar}",
                        flush=True,
                    )
                else:
                    print(f"admin user: {user.username}")
                return 0
            if args.users_cmd == "set-password":
                target = await auth.by_username(session, args.username)
                if target is None:
                    print(f"no user {args.username!r}", file=sys.stderr)
                    return 1
                new = os.environ.get("VT_NEW_PASSWORD") or getpass.getpass("New password: ")
                if (problem := passwords.password_problem(new, target.username)) is not None:
                    print(f"refused: {problem}", file=sys.stderr)
                    return 1
                await auth.set_password(session, target, passwords.hash_password(new), now)
                target.is_active = True
                await auth.revoke_sessions(session, target.id)
                await auth.audit(session, "password_reset_cli", target=target.username)
                await session.commit()
                print(f"password set for {target.username}; their other sessions were signed out")
                return 0
            if args.users_cmd == "signup":
                on = args.state == "on"
                await auth.update_settings(session, {"signup_enabled": on})
                await auth.audit(session, "settings_changed_cli", signup_enabled=on)
                await session.commit()
                print(f"sign-ups are now {'open' if on else 'closed'}")
                return 0
            for u in await auth.list_users(session):
                flags = [u.role]
                if u.is_primary:
                    flags.append("primary")
                if not u.is_active:
                    flags.append("disabled")
                if u.can_run_code:
                    flags.append("code")
                last = u.last_login_at.isoformat(timespec="minutes") if u.last_login_at else "-"
                print(f"{u.username:<32} {','.join(flags):<28} last sign-in {last}")
            return 0
    finally:
        await engine.dispose()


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


def _parse_params(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"--param expects name=value, got {item!r}")
        out[key.strip()] = value.strip()
    return out


async def _backtest(args: argparse.Namespace) -> int:
    import json
    from datetime import UTC, date, datetime, timedelta
    from decimal import Decimal

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from voidtrader.backtest.data import BarCache
    from voidtrader.backtest.engine import Backtester, BacktestSettings
    from voidtrader.backtest.loader import load_strategy
    from voidtrader.backtest.report import build_report, summary_text
    from voidtrader.broker.config import BrokerConfig
    from voidtrader.marketdata.sources import build_registry
    from voidtrader.markets import calendar

    settings = get_settings()
    calendar.configure(settings.extra_closure_dates)
    cls = load_strategy(args.file, args.class_name)
    params = _parse_params(args.param)
    declared = cls.parameters()
    for flag, name in ((args.symbol, "symbol"), (args.tf, "timeframe")):
        if flag is not None:
            if name not in declared:
                raise SystemExit(f"{cls.__name__} has no '{name}' parameter; use --param")
            params[name] = flag
    strategy = cls(**params)

    def day(s: str) -> datetime:
        return datetime.combine(date.fromisoformat(s), datetime.min.time(), tzinfo=UTC)

    end = day(args.end) if args.end else datetime.combine(date.today(), datetime.min.time(), UTC)
    start = day(args.start) if args.start else end - timedelta(days=365)
    bench = None if args.benchmark.lower() == "none" else args.benchmark
    bt_settings = BacktestSettings(
        start=start,
        end=end,
        cash=Decimal(args.cash),
        margin=args.margin,
        spread_bps=args.spread_bps,
        fill_model=args.fill_model,
        extended_hours=args.extended_hours,
        benchmark=bench if bench in (None, "auto") else bench.upper(),
        broker=BrokerConfig.from_settings(settings),
        warmup_bars=args.warmup,
    )

    engine = make_engine(settings.database_url)
    registry = build_registry(settings)
    maker = make_sessionmaker(engine)
    refdata: async_sessionmaker[AsyncSession] | None = maker
    try:
        if args.offline:
            refdata = None
        else:
            try:
                async with maker() as s:
                    await s.execute(text("select 1"))
            except Exception as exc:
                print(
                    f"database unavailable ({type(exc).__name__}); using the built-in "
                    "instrument list",
                    file=sys.stderr,
                )
                refdata = None
        tty = sys.stderr.isatty() and not args.quiet

        def progress(frac: float) -> None:
            if tty:
                print(f"\r  replaying ... {frac * 100:3.0f}%", end="", file=sys.stderr)

        cache = BarCache(settings.data_dir, registry)
        bt = Backtester(strategy, bt_settings, cache, refdata=refdata, progress=progress)
        try:
            result = await bt.run()
        except ValueError as exc:
            print(f"backtest failed: {exc}", file=sys.stderr)
            return 1
        if tty:
            print("\r" + " " * 30 + "\r", end="", file=sys.stderr)
    finally:
        await registry.aclose()
        await engine.dispose()

    report = build_report(result)
    if args.log:
        for ts, level, msg in result.logs:
            print(f"{ts:%Y-%m-%d %H:%M} {level:<7} {msg}")
        print()
    print(summary_text(report))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1)
        print(f"\nreport written to {args.out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="voidtrader")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="load exchanges and instruments")
    p_seed.add_argument("--source", choices=["live", "fixture", "auto"], default="auto")
    p_seed.add_argument("--if-empty", action="store_true", help="only seed an empty database")

    sub.add_parser("marketdata", help="run the market-data ingest worker")
    sub.add_parser("bots", help="run the live bot supervisor")
    sub.add_parser("assets", help="refresh stock borrow/margin flags from Alpaca")
    sub.add_parser(
        "corporate-actions", help="fetch split/dividend/merger announcements from Alpaca"
    )

    p_users = sub.add_parser("users", help="manage sign-in users")
    users_sub = p_users.add_subparsers(dest="users_cmd", required=True)
    users_sub.add_parser(
        "bootstrap", help="create the primary admin if missing; give it ownerless data"
    )
    p_pw = users_sub.add_parser(
        "set-password", help="set a user's password (prompts, or reads VT_NEW_PASSWORD)"
    )
    p_pw.add_argument("username")
    users_sub.add_parser("list", help="list users")
    p_su = users_sub.add_parser("signup", help="open or close public sign-ups")
    p_su.add_argument("state", choices=["on", "off"])

    p_bt = sub.add_parser(
        "backtest",
        help="run a strategy over historical data",
        description="Replay history through the simulated broker and print a report.",
    )
    p_bt.add_argument("file", help="Python file defining a Strategy subclass")
    p_bt.add_argument("--class", dest="class_name", help="strategy class (if several)")
    p_bt.add_argument("--symbol", help="sets the strategy's 'symbol' parameter")
    p_bt.add_argument("--tf", help="sets the strategy's 'timeframe' parameter (1m 5m 15m 1h 1d)")
    p_bt.add_argument("--start", help="first day, YYYY-MM-DD (default: a year before --end)")
    p_bt.add_argument("--end", help="day after the last, YYYY-MM-DD (default: today)")
    p_bt.add_argument("--cash", default="100000", help="starting balance (default 100000)")
    p_bt.add_argument("--margin", action="store_true", help="margin account (shorting, leverage)")
    p_bt.add_argument("--spread-bps", type=float, default=2.0, help="simulated spread (2)")
    p_bt.add_argument("--fill-model", choices=["full", "size_limited"], default="full")
    p_bt.add_argument("--extended-hours", action="store_true", help="include pre/post-market")
    p_bt.add_argument("--benchmark", default="auto", help="symbol to compare with, or none")
    p_bt.add_argument(
        "--warmup", type=int, default=0, help="bars of history fed in before the start (0)"
    )
    p_bt.add_argument(
        "--param", action="append", default=[], metavar="NAME=VALUE", help="strategy parameter"
    )
    p_bt.add_argument("--out", help="write the full JSON report here")
    p_bt.add_argument("--offline", action="store_true", help="don't use the app database")
    p_bt.add_argument("--log", action="store_true", help="print the strategy's log")
    p_bt.add_argument("--quiet", action="store_true", help="no progress output")

    args = parser.parse_args(argv)
    if args.command == "backtest":
        logging.getLogger().setLevel(logging.WARNING)
        return asyncio.run(_backtest(args))
    if args.command == "users":
        logging.getLogger().setLevel(logging.WARNING)
        return asyncio.run(_users(args))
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
    if args.command == "bots":
        from voidtrader.bots.supervisor import run_supervisor

        try:
            return asyncio.run(run_supervisor(get_settings()))
        except KeyboardInterrupt:
            return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
