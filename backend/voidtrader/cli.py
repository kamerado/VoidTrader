"""Command line: ``voidtrader seed`` etc."""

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
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            if if_empty and await count_instruments(session) > 0:
                print("instruments already present; skipping seed")
                return 0
            report = await seed(session, source)
    finally:
        await engine.dispose()
    print(
        f"seeded from {', '.join(report.sources)}: {report.inserted} inserted, "
        f"{report.updated} updated, {report.deactivated} deactivated"
    )
    for err in report.errors:
        print(f"  warning: {err}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="voidtrader")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="load exchanges and instruments")
    p_seed.add_argument("--source", choices=["live", "fixture", "auto"], default="auto")
    p_seed.add_argument("--if-empty", action="store_true", help="only seed an empty database")

    args = parser.parse_args(argv)
    if args.command == "seed":
        return asyncio.run(_seed(args.source, args.if_empty))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
