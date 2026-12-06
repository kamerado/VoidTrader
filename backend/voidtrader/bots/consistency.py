"""Backtest-vs-live consistency check: does a live bot do what its backtest would have done?

A check replays a stretch of a bot's live trading in the backtester:

* the code, class and parameters it actually ran (``BotRun`` snapshots), with the same
  warm-up and extended-hours setting;
* starting from the account's real state at that moment (cash and positions, rebuilt from
  the ledger and the fills), so a bot that was already holding something sells it in the
  replay too;
* over the same bars, fetched as history.

Then the two sets of orders are matched (same symbol and side, close in time) and compared:
which orders happened in only one of them, how far apart the fill prices were (in basis
points, positive = live was worse), and the P&L of each valued at the same final prices.

Live and backtest can't agree perfectly: the live bot fills at real quotes a few seconds
after a bar closes while the backtest fills at the next bar's open plus a modelled spread,
and live bars built from the stream can differ slightly from the provider's history. The
check says how big these differences were and whether any trade happened in only one.
"""

from __future__ import annotations

import bisect
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.bots.models import Bot, BotOrder, BotRun, BotStatus
from voidtrader.broker.models import (
    Account,
    AccountType,
    EquitySnapshot,
    Fill,
    LedgerAccount,
    LedgerEntry,
    Side,
)
from voidtrader.refdata.models import Instrument

#: Longest period one check replays.
MAX_DAYS = 31
#: Default: a matched fill this many basis points worse than the backtest's is "outside".
DEFAULT_TOLERANCE_BPS = 25.0
#: Quantities within this fraction count as the same.
QTY_TOLERANCE = 0.01
MAX_POINTS = 2000

ACTIVE = (BotStatus.STARTING.value, BotStatus.RUNNING.value, BotStatus.STOPPING.value)


class CheckError(ValueError):
    """The check can't be made (shown to the user as is)."""


@dataclass(frozen=True, slots=True)
class Run:
    started_at: datetime
    stopped_at: datetime
    code: str
    class_name: str | None
    params: dict[str, Any]
    warmup_bars: int
    extended_hours: bool


def _iso(d: datetime) -> str:
    return d.isoformat()


async def bot_runs(session: AsyncSession, bot: Bot, now: datetime) -> list[Run]:
    """The bot's live runs, oldest first, each with an end (a run still going ends now)."""
    rows = (
        (
            await session.execute(
                select(BotRun).where(BotRun.bot_id == bot.id).order_by(BotRun.started_at)
            )
        )
        .scalars()
        .all()
    )
    out = []
    for i, r in enumerate(rows):
        end = r.stopped_at
        if end is None:
            latest = i == len(rows) - 1
            end = now if latest and bot.status in ACTIVE else bot.heartbeat_at or now
        out.append(
            Run(
                r.started_at, min(max(end, r.started_at), now), r.code, r.class_name,
                dict(r.params or {}), r.warmup_bars, r.extended_hours,
            )
        )  # fmt: skip
    if not out and bot.started_at is not None:  # ran before runs were recorded
        end = bot.stopped_at or (now if bot.status in ACTIVE else bot.heartbeat_at or now)
        out.append(
            Run(
                bot.started_at, min(end, now), bot.code, bot.class_name, dict(bot.params or {}),
                bot.warmup_bars, bot.extended_hours,
            )
        )  # fmt: skip
    return out


def gaps(runs: Sequence[Run], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Stretches of [start, end] when the bot wasn't running."""
    out = []
    t = start
    for r in sorted(runs, key=lambda r: r.started_at):
        if r.stopped_at <= t:
            continue
        if r.started_at >= end:
            break
        if r.started_at > t:
            out.append((t, r.started_at))
        t = max(t, r.stopped_at)
    if t < end:
        out.append((t, end))
    return [(a, b) for a, b in out if b - a >= timedelta(seconds=1)]


async def account_state(
    session: AsyncSession, account_id: str, at: datetime
) -> tuple[Decimal, list[tuple[str, str, Decimal, Decimal]]]:
    """Cash and positions (instrument id, symbol, qty, cost basis) just before ``at``."""
    cash = (
        await session.execute(
            select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
                LedgerEntry.account_id == account_id,
                LedgerEntry.ledger == LedgerAccount.CASH,
                LedgerEntry.ts < at,
            )
        )
    ).scalar_one()
    qty: dict[str, Decimal] = defaultdict(Decimal)
    for iid, side, q in (
        await session.execute(
            select(Fill.instrument_id, Fill.side, Fill.qty).where(
                Fill.account_id == account_id, Fill.ts < at
            )
        )
    ).all():
        qty[iid] += q if side is Side.BUY else -q
    cost: dict[str, Decimal] = defaultdict(Decimal)
    for inst_id, amount in (
        await session.execute(
            select(LedgerEntry.instrument_id, LedgerEntry.amount).where(
                LedgerEntry.account_id == account_id,
                LedgerEntry.ledger == LedgerAccount.SECURITIES,
                LedgerEntry.ts < at,
            )
        )
    ).all():
        if inst_id is not None:
            cost[inst_id] += amount
    held = [iid for iid, q in qty.items() if q != 0]
    symbols: dict[str, str] = {}
    if held:
        symbols = dict(
            (
                await session.execute(
                    select(Instrument.id, Instrument.symbol).where(Instrument.id.in_(held))
                )
            ).all()
        )
    positions = [(iid, symbols.get(iid, iid), qty[iid], cost[iid]) for iid in held]
    return Decimal(cash), positions


async def prepare(
    session: AsyncSession,
    bot: Bot,
    *,
    now: datetime,
    start: datetime | None = None,
    end: datetime | None = None,
    spread_bps: float = 2.0,
    tolerance_bps: float = DEFAULT_TOLERANCE_BPS,
) -> dict[str, Any]:
    """Everything the replay needs: code, parameters, backtest settings and the check's
    own setup (``spec``). Raises ``CheckError`` when there is nothing to check."""
    runs = await bot_runs(session, bot, now)
    if not runs:
        raise CheckError("This bot hasn't run live yet: start it, then check it later.")
    if start is None and end is None:  # the latest run
        start, end = runs[-1].started_at, runs[-1].stopped_at
    end = min(end or now, now)
    start = start or end - timedelta(days=7)
    if end <= start:
        raise CheckError("the end must be after the start")
    inside = [r for r in runs if r.stopped_at > start and r.started_at < end]
    if not inside:
        raise CheckError("The bot wasn't running in this period.")
    # Before the bot first ran (or after it last stopped) there is nothing to compare.
    start = max(start, inside[0].started_at)
    end = min(end, max(r.stopped_at for r in inside))
    if end - start > timedelta(days=MAX_DAYS):
        raise CheckError(f"Check at most {MAX_DAYS} days at a time.")
    if end - start < timedelta(minutes=1):
        raise CheckError("The bot ran for less than a minute in this period.")

    run = inside[-1]
    notes = []
    version = (run.code, run.class_name, run.params)
    changed = [r for r in inside[:-1] if (r.code, r.class_name, r.params) != version]
    if changed:
        notes.append(
            "The bot's code or parameters changed during this period; the replay uses the "
            f"latest version (from {run.started_at:%Y-%m-%d %H:%M} UTC) throughout."
        )
    off = gaps(runs, start, end)
    if off:
        total = sum((b - a for a, b in off), timedelta())
        notes.append(
            f"The bot wasn't running for {_duration(total)} of this period "
            f"({len(off)} gap{'s' if len(off) != 1 else ''}); backtest orders in those gaps are "
            "marked 'bot was off'."
        )

    account = await session.get(Account, bot.account_id)
    if account is None:
        raise CheckError("the bot's account no longer exists")
    cash, held = await account_state(session, account.id, start)
    book = cash + sum((c for *_, c in held), Decimal(0))
    if book <= 0:
        raise CheckError("The account had no value at the start of this period.")
    if held:
        notes.append(
            "At the start the account held "
            + ", ".join(f"{q.normalize():f} {sym}" for _, sym, q, _ in held)
            + "; the replay starts with the same positions."
        )
    return {
        "name": f"Check: {bot.name}"[:80],
        "code": run.code,
        "class_name": run.class_name,
        "params": run.params,
        "settings": {
            "start": _iso(start),
            "end": _iso(end),
            "cash": str(book),
            "margin": account.type is AccountType.MARGIN,
            "spread_bps": spread_bps,
            "fill_model": "full",
            "extended_hours": run.extended_hours,
            "benchmark": None,
            "warmup_bars": run.warmup_bars,
            "initial_positions": [[sym, str(q), str(c)] for _, sym, q, c in held],
        },
        "spec": {
            "bot_id": bot.id,
            "account_id": account.id,
            "tolerance_bps": tolerance_bps,
            "gaps": [[_iso(a), _iso(b)] for a, b in off],
            "notes": notes,
        },
    }


def _duration(d: timedelta) -> str:
    mins = d.total_seconds() / 60
    if mins < 90:
        return f"{mins:.0f} min"
    if mins < 48 * 60:
        return f"{mins / 60:.1f} h"
    return f"{mins / 1440:.1f} days"


# --------------------------------------------------------------------------- live side


async def live_fills(
    session: AsyncSession, bot_id: str, start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Fills of the bot's own orders in [start, end]."""
    rows = (
        await session.execute(
            select(Fill, Instrument.symbol, BotOrder.tag)
            .join(BotOrder, BotOrder.order_id == Fill.order_id)
            .join(Instrument, Instrument.id == Fill.instrument_id)
            .where(BotOrder.bot_id == bot_id, Fill.ts >= start, Fill.ts <= end)
            .order_by(Fill.ts)
        )
    ).all()
    return [
        {
            "order_id": f.order_id,
            "ts": f.ts,
            "symbol": sym,
            "side": f.side.value,
            "qty": float(f.qty),
            "price": float(f.price),
            "commission": float(f.commission),
            "tag": tag,
        }
        for f, sym, tag in rows
    ]


async def live_equity(
    session: AsyncSession, account_id: str, start: datetime, end: datetime
) -> list[tuple[datetime, float]]:
    """The account's recorded value over the period, net of deposits made during it."""
    rows = (
        await session.execute(
            select(EquitySnapshot.ts, EquitySnapshot.equity, EquitySnapshot.capital)
            .where(
                EquitySnapshot.account_id == account_id,
                EquitySnapshot.ts >= start,
                EquitySnapshot.ts <= end,
            )
            .order_by(EquitySnapshot.ts)
        )
    ).all()
    if not rows:
        return []
    base = rows[0][2]
    return [(ts, float(eq - (cap - base))) for ts, eq, cap in rows]


# --------------------------------------------------------------------------- comparison


@dataclass(slots=True)
class OrderFills:
    """One order's fills combined: total quantity at the average price."""

    order_id: str
    symbol: str
    side: str
    qty: float
    price: float
    commission: float
    ts: datetime  # first fill
    fills: int
    tag: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": _iso(self.ts),
            "qty": self.qty,
            "price": self.price,
            "commission": round(self.commission, 6),
            "fills": self.fills,
        }


def by_order(fills: Iterable[dict[str, Any]]) -> list[OrderFills]:
    out: dict[str, OrderFills] = {}
    value: dict[str, float] = defaultdict(float)
    for f in fills:
        oid = f["order_id"]
        value[oid] += f["qty"] * f["price"]
        o = out.get(oid)
        if o is None:
            out[oid] = OrderFills(
                oid, f["symbol"], f["side"], f["qty"], f["price"], f["commission"], f["ts"], 1,
                f.get("tag"),
            )  # fmt: skip
            continue
        o.qty += f["qty"]
        o.commission += f["commission"]
        o.fills += 1
        o.ts = min(o.ts, f["ts"])
    for oid, o in out.items():
        o.price = value[oid] / o.qty if o.qty else o.price
    return sorted(out.values(), key=lambda o: o.ts)


def match(
    live: Sequence[OrderFills], replay: Sequence[OrderFills], window: timedelta
) -> list[tuple[OrderFills | None, OrderFills | None]]:
    """Pair live and backtest orders: same symbol and side, first fills at most ``window``
    apart; the closest pairs in time are taken first."""
    by_key: dict[tuple[str, str], list[int]] = defaultdict(list)
    for j, b in enumerate(replay):
        by_key[(b.symbol, b.side)].append(j)
    cands: list[tuple[float, float, int, int]] = []
    for i, a in enumerate(live):
        idx = by_key.get((a.symbol, a.side), [])
        times = [replay[j].ts for j in idx]
        lo = bisect.bisect_left(times, a.ts - window)
        hi = bisect.bisect_right(times, a.ts + window)
        for j in idx[lo:hi]:
            b = replay[j]
            dt = abs((a.ts - b.ts).total_seconds())
            cands.append((dt, abs(a.qty - b.qty) / max(b.qty, 1e-12), i, j))
    cands.sort()
    used_l: set[int] = set()
    used_r: set[int] = set()
    pairs: list[tuple[OrderFills | None, OrderFills | None]] = []
    for _, _, i, j in cands:
        if i in used_l or j in used_r:
            continue
        used_l.add(i)
        used_r.add(j)
        pairs.append((live[i], replay[j]))
    pairs += [(a, None) for i, a in enumerate(live) if i not in used_l]
    pairs += [(None, b) for j, b in enumerate(replay) if j not in used_r]
    pairs.sort(key=lambda p: (p[0] or p[1]).ts)  # type: ignore[union-attr]
    return pairs


def cost_bps(side: str, live: float, backtest: float) -> float:
    """How much worse the live price was, in basis points (negative: better)."""
    if not backtest:
        return 0.0
    diff = (live - backtest) / backtest * 10_000
    return diff if side == "buy" else -diff


def fills_pnl(
    orders: Iterable[OrderFills], marks: dict[str, float], mult: dict[str, float]
) -> float:
    """Cash from the orders plus the net position they left, valued at ``marks``."""
    cash = 0.0
    net: dict[str, float] = defaultdict(float)
    for o in orders:
        m = mult.get(o.symbol, 1.0)
        signed = o.qty if o.side == "buy" else -o.qty
        cash -= signed * o.price * m + o.commission
        net[o.symbol] += signed
    return cash + sum(q * marks.get(s, 0.0) * mult.get(s, 1.0) for s, q in net.items())


def _in_gap(ts: datetime, off: Sequence[tuple[datetime, datetime]], slack: timedelta) -> bool:
    return any(a <= ts <= b + slack for a, b in off)


def _round(x: float | None, n: int = 2) -> float | None:
    return None if x is None else round(x, n)


def compare(
    live_raw: Sequence[dict[str, Any]],
    replay_raw: Sequence[dict[str, Any]],
    *,
    window: timedelta,
    off: Sequence[tuple[datetime, datetime]],
    tolerance_bps: float,
    spread_bps: float,
    marks: dict[str, float],
    mult: dict[str, float],
) -> dict[str, Any]:
    """The comparison shown on the check's page."""
    live, replay = by_order(live_raw), by_order(replay_raw)
    rows: list[dict[str, Any]] = []
    costs: list[float] = []
    n: dict[str, int] = defaultdict(int)
    bot_off_orders: list[OrderFills] = []
    for a, b in match(live, replay, window):
        o = a or b
        assert o is not None
        row: dict[str, Any] = {
            "symbol": o.symbol,
            "side": o.side,
            "tag": (a.tag if a else None) or (b.tag if b else None),
            "live": a.to_dict() if a else None,
            "backtest": b.to_dict() if b else None,
            "time_diff_s": None,
            "price_diff_bps": None,
            "qty_diff_pct": None,
            "ok": False,
        }
        if a and b:
            c = cost_bps(o.side, a.price, b.price)
            dq = (a.qty - b.qty) / b.qty if b.qty else 0.0
            costs.append(c)
            row["status"] = "matched"
            row["time_diff_s"] = round((a.ts - b.ts).total_seconds(), 1)
            row["price_diff_bps"] = round(c, 2)
            row["qty_diff_pct"] = round(dq * 100, 3)
            qty_ok = abs(dq) <= QTY_TOLERANCE
            row["ok"] = qty_ok and c <= tolerance_bps
            n["matched"] += 1
            n["qty_mismatch"] += not qty_ok
            n["outside"] += c > tolerance_bps
        elif a:
            row["status"] = "live_only"
            n["live_only"] += 1
        else:
            assert b is not None
            if _in_gap(b.ts, off, window):
                row["status"] = "bot_off"
                row["ok"] = True
                bot_off_orders.append(b)
                n["bot_off"] += 1
            else:
                row["status"] = "backtest_only"
                n["backtest_only"] += 1
        rows.append(row)

    unmatched = n["live_only"] + n["backtest_only"]
    compared = n["matched"] + unmatched
    live_pnl = fills_pnl(live, marks, mult)
    bt_pnl = fills_pnl(replay, marks, mult)
    mean = statistics.fmean(costs) if costs else None
    summary: dict[str, Any] = {
        "live_orders": len(live),
        "backtest_orders": len(replay),
        "matched": n["matched"],
        "live_only": n["live_only"],
        "backtest_only": n["backtest_only"],
        "bot_off": n["bot_off"],
        "qty_mismatches": n["qty_mismatch"],
        "outside_tolerance": n["outside"],
        "match_rate": _round(n["matched"] / compared, 4) if compared else None,
        "price_diff_bps": {
            "mean": _round(mean),
            "median": _round(statistics.median(costs)) if costs else None,
            "worst": _round(max(costs)) if costs else None,
            "best": _round(min(costs)) if costs else None,
        },
        "live_pnl": round(live_pnl, 2),
        "backtest_pnl": round(bt_pnl, 2),
        "backtest_pnl_bot_on": round(
            bt_pnl - fills_pnl(bot_off_orders, marks, mult) if bot_off_orders else bt_pnl, 2
        ),
        "live_fees": round(sum(o.commission for o in live), 2),
        "backtest_fees": round(sum(o.commission for o in replay), 2),
        "suggested_spread_bps": (
            round(max(spread_bps + 2 * mean, 0.0), 1)
            if mean is not None and len(costs) >= 3 and abs(mean) >= 1
            else None
        ),
    }
    verdict, reasons = _verdict(summary, tolerance_bps, spread_bps)
    return {
        "verdict": verdict,
        "reasons": reasons,
        "summary": summary,
        "rows": rows,
        "tolerance_bps": tolerance_bps,
        "window_s": window.total_seconds(),
        "marks": marks,
    }


def _plural(k: int, word: str) -> str:
    return f"{k} {word}{'' if k == 1 else 's'}"


def _verdict(s: dict[str, Any], tol: float, spread: float) -> tuple[str, list[str]]:
    reasons: list[str] = []
    unmatched = s["live_only"] + s["backtest_only"]
    if s["matched"] + unmatched == 0:
        return "no_trades", [
            "Neither the live bot nor the replay traded in this period, so there is nothing "
            "to compare yet. Check again once the bot has traded."
        ]
    if s["live_only"]:
        reasons.append(f"{_plural(s['live_only'], 'order')} filled live but not in the backtest.")
    if s["backtest_only"]:
        reasons.append(
            f"{_plural(s['backtest_only'], 'order')} filled in the backtest but not live."
        )
    if unmatched:
        reasons.append(
            "Orders in only one of them usually mean the signal was borderline: slightly "
            "different bars (live bars are built from the stream, the replay uses the "
            "provider's history) tipped it one way live and the other way in the replay."
        )
    if s["qty_mismatches"]:
        reasons.append(
            f"{_plural(s['qty_mismatches'], 'matched order')} had a different quantity "
            "(often sizing from equity, which differs once earlier fills differed)."
        )
    p = s["price_diff_bps"]
    if s["outside_tolerance"]:
        reasons.append(
            f"{_plural(s['outside_tolerance'], 'fill')} "
            f"{'was' if s['outside_tolerance'] == 1 else 'were'} more than {tol:g} bp "
            f"worse live than in the backtest (worst {p['worst']:+.1f} bp)."
        )
    if p["mean"] is not None:
        better = "worse" if p["mean"] >= 0 else "better"
        reasons.append(
            f"On average live fills were {abs(p['mean']):.1f} bp {better} than the backtest's "
            f"(it models a {spread:g} bp spread)."
        )
    if s["suggested_spread_bps"] is not None and p["mean"] is not None and p["mean"] > 1:
        reasons.append(
            f"For more realistic backtests of this bot, use a spread of about "
            f"{s['suggested_spread_bps']:g} bp."
        )
    if s["bot_off"]:
        reasons.append(
            f"{_plural(s['bot_off'], 'backtest order')} fell while the live bot wasn't running "
            "(not counted as differences)."
        )
    if unmatched == 0 and not s["qty_mismatches"] and not s["outside_tolerance"]:
        return "consistent", [
            f"Every order matched: same trades, quantities within {QTY_TOLERANCE:.0%} and "
            f"prices within {tol:g} bp.",
            *reasons,
        ]
    rate = s["match_rate"] or 0.0
    off = s["qty_mismatches"] + s["outside_tolerance"]
    if rate >= 0.9 and off <= max(1, 0.1 * s["matched"]):
        return "close", reasons
    return "different", reasons


def downsample(points: Sequence[tuple[datetime, float]], n: int = MAX_POINTS) -> list[Any]:
    if len(points) <= n:
        idx: Sequence[int] = range(len(points))
    else:
        step = len(points) / n
        idx = sorted({int(i * step) for i in range(n)} | {len(points) - 1})
    return [[_iso(points[i][0]), round(points[i][1], 2)] for i in idx]
