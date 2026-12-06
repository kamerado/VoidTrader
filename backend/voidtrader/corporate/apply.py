"""Apply corporate actions to positions, tax lots, orders, the ledger and reference data —
what a broker's corporate-actions team does overnight.

Rules (US retail practice):

* **Who is affected:** positions held before the open on the ex/effective date. Lots
  opened on or after that day were bought at post-event prices and are left alone; the
  same goes for orders entered on or after it.
* **Splits / stock dividends:** share counts scale, total cost stays the same (so the
  per-share cost scales inversely). Whole shares only for stocks: the fraction is paid
  out as *cash in lieu* at the post-split price, which realizes a small gain or loss.
* **Cash dividends:** earned on the ex-date (a receivable that counts towards equity),
  paid on the payable date. Shorts owe the dividend to the lender of the shares.
* **Open orders (FINRA Rule 5330):** on a cash dividend, buy limits and sell stops are
  reduced by the dividend; sell limits and buy stops are not. On a forward split or stock
  dividend, quantity scales up and prices scale down. Reverse splits cancel open orders.
* **Name changes:** the position keeps its history under the new ticker.
* **Mergers:** cash mergers close the position at the deal price; stock mergers swap it for
  the acquirer's shares, carrying the cost basis and holding period over.
* **Spin-offs:** holders receive the new company's shares; the cost basis is split by
  market value.
* **Worthless removals / delistings:** the position is written off.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from fractions import Fraction

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.execution import close_order, lock_account, record_event
from voidtrader.broker.ledger import Leg, cash_round, post
from voidtrader.broker.margin import NEW_YORK
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    ExecType,
    LedgerAccount,
    Order,
    OrderStatus,
    OrderType,
    Position,
    PositionLot,
    Side,
)
from voidtrader.corporate.models import (
    ActionStatus,
    ActionType,
    CorporateAction,
    CorporateActionEntry,
    EntryStatus,
)
from voidtrader.marketdata.store import BarCoverage, BarRow
from voidtrader.refdata.models import Instrument, InstrumentStatus
from voidtrader.refdata.seed import US_EQUITY_EXCHANGES
from voidtrader.watchlists.models import WatchlistItem

QTY_STEP = Decimal("1e-12")
MERGERS = (ActionType.CASH_MERGER, ActionType.STOCK_MERGER, ActionType.STOCK_AND_CASH_MERGER)

#: instrument id -> (last trade price, its time), or None when unknown.
PriceFor = Callable[[str], tuple[Decimal, datetime] | None]


def ex_start(d: date) -> datetime:
    """Midnight New York at the start of ``d``: positions held before this are affected."""
    return datetime.combine(d, time(0), tzinfo=NEW_YORK).astimezone(UTC)


def whole(qty: Decimal, lot: Decimal) -> Decimal:
    """Round towards zero to a multiple of the lot size."""
    n = (abs(qty) / lot).to_integral_value(ROUND_DOWN) * lot
    return n if qty >= 0 else -n


def to_tick(price: Decimal, tick: Decimal, rounding: str = ROUND_HALF_UP) -> Decimal:
    return (price / tick).to_integral_value(rounding) * tick


def fmt(q: Decimal) -> str:
    s = f"{q.normalize():f}"
    return "0" if s in ("-0", "0") else s


def money(x: Decimal) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def split_label(t: ActionType, rate: Decimal) -> str:
    if t is ActionType.STOCK_DIVIDEND:
        return f"{fmt(((rate - 1) * 100).quantize(Decimal('0.0001')))}% stock dividend"
    f = Fraction(rate).limit_denominator(1000)
    kind = "reverse split" if rate < 1 else "split"
    return f"{f.numerator}-for-{f.denominator} {kind}"


def describe(a: CorporateAction) -> str:
    """One-line description of an announcement."""
    match a.type:
        case ActionType.FORWARD_SPLIT | ActionType.REVERSE_SPLIT | ActionType.STOCK_DIVIDEND:
            return split_label(a.type, a.rate or Decimal(1))
        case ActionType.CASH_DIVIDEND:
            kind = "Special dividend" if a.special else "Dividend"
            return f"{kind} ${fmt(a.cash or Decimal(0))}/share"
        case ActionType.NAME_CHANGE:
            return f"Symbol change to {a.new_symbol}"
        case ActionType.CASH_MERGER:
            return f"Acquired for ${fmt(a.cash or Decimal(0))}/share in cash"
        case ActionType.STOCK_MERGER:
            return f"Merger: {fmt(a.rate or Decimal(0))} {a.new_symbol} per share"
        case ActionType.STOCK_AND_CASH_MERGER:
            return (
                f"Merger: {fmt(a.rate or Decimal(0))} {a.new_symbol} + "
                f"${fmt(a.cash or Decimal(0))} per share"
            )
        case ActionType.SPIN_OFF:
            return f"Spin-off: {fmt(a.rate or Decimal(0))} {a.new_symbol} per share"
        case ActionType.WORTHLESS:
            return "Delisted as worthless"


@dataclass(slots=True)
class Outcome:
    accounts: set[str] = field(default_factory=set)  # balances/positions changed
    orders: set[str] = field(default_factory=set)  # orders adjusted or canceled
    #: Split-like events: (instrument, ex start, price factor) so prices seen before the
    #: ex-date can be scaled to post-split terms.
    price_adjust: tuple[str, datetime, Decimal] | None = None
    instruments: set[str] = field(default_factory=set)  # renamed / deactivated
    notices: dict[str, list[str]] = field(default_factory=dict)  # account -> messages

    def notify(self, account_id: str, message: str) -> None:
        self.accounts.add(account_id)
        self.notices.setdefault(account_id, []).append(message)


class Applier:
    def __init__(
        self, session: AsyncSession, action: CorporateAction, now: datetime, price_for: PriceFor
    ) -> None:
        self.s = session
        self.a = action
        self.now = now
        self.price_for = price_for
        self.start = ex_start(action.effective_date)
        self.out = Outcome()
        self._accounts: dict[str, Account] = {}

    # ------------------------------------------------------------------ lookups

    async def instrument(self, symbol: str | None, active_only: bool = True) -> Instrument | None:
        if not symbol:
            return None
        stmt = select(Instrument).where(
            Instrument.symbol == symbol, Instrument.exchange_code.in_(US_EQUITY_EXCHANGES)
        )
        if active_only:
            stmt = stmt.where(Instrument.status == InstrumentStatus.ACTIVE)
        # 'active' sorts before 'inactive'
        return (await self.s.execute(stmt.order_by(Instrument.status).limit(1))).scalar()

    async def lots(
        self, account_id: str, instrument_id: str, before: datetime | None
    ) -> list[PositionLot]:
        stmt = select(PositionLot).where(
            PositionLot.account_id == account_id, PositionLot.instrument_id == instrument_id
        )
        if before is not None:
            stmt = stmt.where(PositionLot.opened_at < before)
        stmt = stmt.order_by(PositionLot.opened_at, PositionLot.id)
        return list((await self.s.execute(stmt)).scalars())

    async def holders(self, instrument_id: str, before: datetime | None) -> list[str]:
        stmt = select(PositionLot.account_id).where(PositionLot.instrument_id == instrument_id)
        if before is not None:
            stmt = stmt.where(PositionLot.opened_at < before)
        return sorted(set((await self.s.execute(stmt.distinct())).scalars()))

    async def pending_orders(self, instrument_id: str, before: datetime | None) -> list[Order]:
        stmt = select(Order).where(
            Order.instrument_id == instrument_id, Order.status.in_(PENDING_STATUSES)
        )
        if before is not None:
            stmt = stmt.where(Order.created_at < before)
        return list((await self.s.execute(stmt.order_by(Order.created_at))).scalars())

    async def lock(self, account_ids: Iterable[str]) -> None:
        """Lock accounts in a fixed order (no deadlocks with the API / fill engine)."""
        for aid in sorted(set(account_ids) - set(self._accounts)):
            self._accounts[aid] = await lock_account(self.s, aid)

    def price(self, instrument_id: str) -> Decimal | None:
        p = self.price_for(instrument_id)
        return p[0] if p else None

    # ------------------------------------------------------------------ bookkeeping

    async def take(self, lots: list[PositionLot], qty: Decimal, ccy: str) -> Decimal:
        """Remove ``qty`` (absolute) from ``lots`` oldest-first; returns the cost removed."""
        remaining, cost_out = qty, Decimal(0)
        for lot in lots:
            if remaining == 0:
                break
            if lot.qty == 0:
                continue
            n = min(remaining, abs(lot.qty))
            if n == abs(lot.qty):
                part = lot.cost
                lot.qty, lot.cost = Decimal(0), Decimal(0)
            else:
                part = cash_round(lot.cost * n / abs(lot.qty), ccy)
                lot.qty -= n if lot.qty > 0 else -n
                lot.cost -= part
            cost_out += part
            remaining -= n
        for lot in lots:
            if lot.qty == 0:
                await self.s.delete(lot)
        return cost_out

    async def sync_position(
        self, account_id: str, instrument_id: str, realized: Decimal = Decimal(0)
    ) -> Position | None:
        """Recompute a position from its lots (qty and cost basis are their sums)."""
        await self.s.flush()
        lots = await self.lots(account_id, instrument_id, None)
        pos = await self.s.get(Position, (account_id, instrument_id))
        qty = sum((lot.qty for lot in lots), Decimal(0))
        if qty == 0:
            for lot in lots:
                await self.s.delete(lot)
            if pos is not None:
                await self.s.delete(pos)
            return None
        if pos is None:
            pos = Position(
                account_id=account_id,
                instrument_id=instrument_id,
                qty=Decimal(0),
                cost_basis=Decimal(0),
                realized_pnl=Decimal(0),
                opened_at=min(lot.opened_at for lot in lots),
            )
            self.s.add(pos)
        pos.qty = qty
        pos.cost_basis = sum((lot.cost for lot in lots), Decimal(0))
        pos.realized_pnl += realized
        return pos

    def post_cash(
        self,
        account_id: str,
        inst: Instrument,
        cash_in: Decimal,
        cost_out: Decimal,
        kind: str,
        memo: str,
    ) -> Decimal:
        """Cash received for removed shares, against their cost. Returns realized P&L."""
        realized = cash_in - cost_out
        post(
            self.s,
            account_id,
            self._accounts[account_id].base_currency,
            [
                Leg(LedgerAccount.CASH, cash_in),
                Leg(LedgerAccount.SECURITIES, -cost_out),
                Leg(LedgerAccount.REALIZED_PNL, -realized),
            ],
            kind,
            self.now,
            instrument_id=inst.id,
            memo=memo[:200],
        )
        return realized

    def entry(
        self,
        account_id: str,
        inst: Instrument,
        qty: Decimal,
        memo: str,
        cash: Decimal = Decimal(0),
        status: EntryStatus = EntryStatus.DONE,
        pay_date: date | None = None,
    ) -> None:
        self.s.add(
            CorporateActionEntry(
                action_id=self.a.id,
                account_id=account_id,
                instrument_id=inst.id,
                ts=self.now,
                qty=qty,
                cash=cash,
                status=status,
                pay_date=pay_date,
                memo=memo[:300],
            )
        )
        self.out.notify(account_id, memo)

    def cancel(self, orders: list[Order], reason: str) -> None:
        for o in orders:
            close_order(self.s, o, OrderStatus.CANCELED, self.now, reason[:200])
            self.out.orders.add(o.id)
            self.out.accounts.add(o.account_id)

    def skip(self, note: str) -> Outcome:
        self.a.status = ActionStatus.SKIPPED
        self.a.note = note[:200]
        return self.out

    async def deactivate(self, inst: Instrument) -> None:
        inst.status = InstrumentStatus.INACTIVE
        self.out.instruments.add(inst.id)

    async def drop_bar_cache(self, instrument_id: str) -> None:
        """Cached history is split-adjusted as of when it was fetched: refetch it."""
        await self.s.execute(delete(BarRow).where(BarRow.instrument_id == instrument_id))
        await self.s.execute(delete(BarCoverage).where(BarCoverage.instrument_id == instrument_id))

    async def fraction_in_lieu(
        self, account_id: str, inst: Instrument, lots: list[PositionLot], price: Decimal | None
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Pay out the fractional share of ``lots`` (cash in lieu).
        Returns (fraction, cash in, cost out)."""
        exact = sum((lot.qty for lot in lots), Decimal(0))
        frac = exact - whole(exact, inst.lot_size)
        if frac == 0:
            return Decimal(0), Decimal(0), Decimal(0)
        ccy = self._accounts[account_id].base_currency
        cost_out = await self.take(lots, abs(frac), ccy)
        cash_in = cash_round(frac * price * inst.multiplier, ccy) if price else cost_out
        return frac, cash_in, cost_out

    # ------------------------------------------------------------------ dispatch

    async def run(self) -> Outcome:
        a = self.a
        match a.type:
            case ActionType.FORWARD_SPLIT | ActionType.REVERSE_SPLIT | ActionType.STOCK_DIVIDEND:
                await self.split()
            case ActionType.CASH_DIVIDEND:
                await self.cash_dividend()
            case ActionType.NAME_CHANGE:
                await self.name_change()
            case _ if a.type in MERGERS:
                await self.merger()
            case ActionType.SPIN_OFF:
                await self.spin_off()
            case ActionType.WORTHLESS:
                await self.worthless()
        if a.status is ActionStatus.PENDING:
            a.status = ActionStatus.APPLIED
        a.applied_at = self.now
        return self.out

    # ------------------------------------------------------------------ splits

    async def split(self) -> None:
        a = self.a
        r = a.rate
        inst = await self.instrument(a.symbol)
        if inst is None:
            self.skip(f"{a.symbol} isn't listed here")
            return
        if not r or r <= 0 or r == 1:
            self.skip("no usable split ratio")
            return
        label = split_label(a.type, r)
        holders = await self.holders(inst.id, self.start)
        orders = await self.pending_orders(inst.id, self.start)
        await self.lock([*holders, *(o.account_id for o in orders)])

        last = self.price_for(inst.id)
        # Price after the split: the last trade is pre-split unless it's from the ex-date.
        post_price = (last[0] if last[1] >= self.start else last[0] / r) if last else None
        for aid in holders:
            lots = await self.lots(aid, inst.id, self.start)
            before = sum((lot.qty for lot in lots), Decimal(0))
            for lot in lots:
                lot.qty = (lot.qty * r).quantize(QTY_STEP)
            frac, cash_in, cost_out = await self.fraction_in_lieu(aid, inst, lots, post_price)
            after = before * r - frac
            memo = f"{inst.symbol} {label}: {fmt(before)} → {fmt(after.quantize(QTY_STEP))} shares"
            realized = Decimal(0)
            if frac:
                memo += f"; cash in lieu of {fmt(abs(frac))} share: {money(cash_in)}"
                realized = self.post_cash(aid, inst, cash_in, cost_out, "split", memo)
            await self.sync_position(aid, inst.id, realized)
            self.entry(aid, inst, before, memo, cash=cash_in)

        if r < 1:
            self.cancel(
                orders, f"canceled: {inst.symbol} {label} (reverse splits cancel open orders)"
            )
        else:
            for o in orders:
                self._scale_order(o, r, label, inst)
        await self.drop_bar_cache(inst.id)
        self.out.price_adjust = (inst.id, self.start, 1 / r)

    def _scale_order(self, o: Order, r: Decimal, label: str, inst: Instrument) -> None:
        new_rem = whole((o.qty - o.filled_qty) * r, inst.lot_size)
        if new_rem <= 0:
            self.cancel([o], f"canceled: {inst.symbol} {label}")
            return
        old = (o.qty, o.limit_price, o.stop_price)
        o.qty = o.filled_qty + new_rem
        for attr in ("limit_price", "stop_price", "reserve_price", "hwm", "trail_amount"):
            v = getattr(o, attr)
            if v is not None:
                setattr(o, attr, max(inst.tick_size, to_tick(v / r, inst.tick_size)))
        record_event(
            self.s,
            o,
            ExecType.REPLACED,
            self.now,
            reason=f"adjusted for the {label}",
            old_qty=old[0],
            old_limit_price=old[1],
            old_stop_price=old[2],
        )
        self.out.orders.add(o.id)
        self.out.accounts.add(o.account_id)

    # ------------------------------------------------------------------ dividends

    async def cash_dividend(self) -> None:
        a = self.a
        inst = await self.instrument(a.symbol)
        if inst is None:
            self.skip(f"{a.symbol} isn't listed here")
            return
        cash = a.cash
        if not cash or cash <= 0:
            self.skip("no dividend amount")
            return
        holders = await self.holders(inst.id, self.start)
        orders = await self.pending_orders(inst.id, self.start)
        await self.lock([*holders, *(o.account_id for o in orders)])
        pay = max(a.payable_date or a.effective_date, a.effective_date)
        for aid in holders:
            ccy = self._accounts[aid].base_currency
            qty = sum((lot.qty for lot in await self.lots(aid, inst.id, self.start)), Decimal(0))
            amount = cash_round(qty * cash * inst.multiplier, ccy)
            if amount == 0:
                continue
            what = "special dividend" if a.special else "dividend"
            memo = (
                f"{inst.symbol} {what} ${fmt(cash)} x {fmt(qty)} = {money(amount)}, "
                f"paid {pay:%b %d}"
                if qty > 0
                else f"{inst.symbol} {what} owed on a short position: ${fmt(cash)} x "
                f"{fmt(-qty)} = {money(-amount)}, charged {pay:%b %d}"
            )
            post(
                self.s,
                aid,
                ccy,
                [Leg(LedgerAccount.RECEIVABLE, amount), Leg(LedgerAccount.DIVIDENDS, -amount)],
                "dividend",
                self.now,
                instrument_id=inst.id,
                memo=memo[:200],
            )
            self.entry(aid, inst, qty, memo, amount, EntryStatus.PENDING, pay)
        for o in orders:
            self._reduce_order(o, cash, inst)

    def _reduce_order(self, o: Order, d: Decimal, inst: Instrument) -> None:
        """FINRA Rule 5330: buy limits and sell stops drop by the dividend (rounded down)."""
        if o.side is Side.BUY:
            attrs = ["limit_price", "reserve_price"] if o.type is OrderType.LIMIT else []
        else:
            attrs = {
                OrderType.STOP: ["stop_price"],
                OrderType.STOP_LIMIT: ["stop_price", "limit_price"],
                OrderType.TRAILING_STOP: ["stop_price", "hwm"],
            }.get(o.type, [])
        changes = {k: getattr(o, k) for k in attrs if getattr(o, k) is not None}
        if not changes:
            return
        new = {k: to_tick(v - d, inst.tick_size, ROUND_DOWN) for k, v in changes.items()}
        if any(v <= 0 for v in new.values()):
            self.cancel([o], f"canceled: the {inst.symbol} dividend exceeds the order price")
            return
        old_limit, old_stop = o.limit_price, o.stop_price
        for k, v in new.items():
            setattr(o, k, v)
        record_event(
            self.s,
            o,
            ExecType.REPLACED,
            self.now,
            reason=f"reduced by the ${fmt(d)} dividend",
            old_limit_price=old_limit,
            old_stop_price=old_stop,
        )
        self.out.orders.add(o.id)
        self.out.accounts.add(o.account_id)

    # ------------------------------------------------------------------ symbol changes

    async def name_change(self) -> None:
        a = self.a
        inst = await self.instrument(a.symbol)
        if inst is None:
            self.skip(f"{a.symbol} isn't listed here")
            return
        if not a.new_symbol or a.new_symbol == a.symbol:
            self.skip("same ticker (identifier change only)")
            return
        target = await self.instrument(a.new_symbol, active_only=False)
        holders = await self.holders(inst.id, None)
        if target is None:  # rename in place: orders, positions and history follow
            await self.lock(holders)
            for aid in holders:
                pos = await self.s.get(Position, (aid, inst.id))
                qty = pos.qty if pos else Decimal(0)
                self.entry(aid, inst, qty, f"{a.symbol} now trades as {a.new_symbol}")
            inst.symbol = a.new_symbol
            self.out.instruments.add(inst.id)
            return
        # The new ticker is already listed (as its own instrument): move holdings over.
        orders = await self.pending_orders(inst.id, None)
        await self.lock([*holders, *(o.account_id for o in orders)])
        for aid in holders:
            old_pos = await self.s.get(Position, (aid, inst.id))
            qty = old_pos.qty if old_pos else Decimal(0)
            realized = old_pos.realized_pnl if old_pos else Decimal(0)
            for lot in await self.lots(aid, inst.id, None):
                lot.instrument_id = target.id
            if old_pos is not None:
                await self.s.delete(old_pos)
            await self.sync_position(aid, target.id, realized)
            self.entry(aid, inst, qty, f"{a.symbol} now trades as {a.new_symbol}")
        self.cancel(
            orders, f"canceled: {a.symbol} now trades as {a.new_symbol}; place it again there"
        )
        await self._move_watchlists(inst.id, target.id)
        target.status = InstrumentStatus.ACTIVE
        await self.deactivate(inst)

    async def _move_watchlists(self, old_id: str, new_id: str) -> None:
        items = list(
            (
                await self.s.execute(
                    select(WatchlistItem).where(WatchlistItem.instrument_id.in_((old_id, new_id)))
                )
            ).scalars()
        )
        has_new = {i.watchlist_id for i in items if i.instrument_id == new_id}
        for item in items:
            if item.instrument_id != old_id:
                continue
            if item.watchlist_id in has_new:
                await self.s.delete(item)
            else:
                item.instrument_id = new_id

    # ------------------------------------------------------------------ mergers

    async def merger(self) -> None:
        a = self.a
        inst = await self.instrument(a.symbol)
        if inst is None:
            self.skip(f"{a.symbol} isn't listed here")
            return
        stock = a.type is not ActionType.CASH_MERGER
        target = await self.instrument(a.new_symbol) if stock else None
        if target is not None and target.id == inst.id:
            target = None
        rate = a.rate if stock and target is not None else None
        cash = a.cash or Decimal(0)
        holders = await self.holders(inst.id, None)
        orders = await self.pending_orders(inst.id, None)
        await self.lock([*holders, *(o.account_id for o in orders)])
        tp = self.price(target.id) if target is not None else None
        missing = stock and target is None
        for aid in holders:
            ccy = self._accounts[aid].base_currency
            lots = await self.lots(aid, inst.id, None)
            qty = sum((lot.qty for lot in lots), Decimal(0))
            total_cost = sum((lot.cost for lot in lots), Decimal(0))
            cash_part = cash_round(qty * cash * inst.multiplier, ccy)
            new_exact = qty * rate if rate else Decimal(0)
            stock_cost = self._stock_cost(total_cost, cash_part, new_exact, tp, ccy)
            cash_cost = total_cost - stock_cost
            in_lieu = frac_cost = frac = Decimal(0)
            new_lots: list[PositionLot] = []
            if rate and target is not None:
                new_lots = self._carry_lots(aid, lots, target, rate, stock_cost, qty, ccy)
                await self.s.flush()
                frac, in_lieu, frac_cost = await self.fraction_in_lieu(aid, target, new_lots, tp)
            for lot in lots:
                await self.s.delete(lot)
            parts = []
            if rate and target is not None:
                parts.append(f"{fmt((new_exact - frac).quantize(QTY_STEP))} {target.symbol}")
            if cash_part:
                parts.append(money(cash_part))
            if frac:
                parts.append(f"cash in lieu {money(in_lieu)}")
            memo = f"{inst.symbol} {describe(a).lower()}: {fmt(qty)} shares → " + (
                " + ".join(parts) or "nothing"
            )
            if missing:
                memo += f" ({a.new_symbol} isn't tracked here, so that part is valued at $0)"
            realized = self.post_cash(
                aid, inst, cash_part + in_lieu, cash_cost + frac_cost, "merger", memo
            )
            await self.sync_position(aid, inst.id)
            if target is not None and rate:
                await self.sync_position(aid, target.id, realized)
            self.entry(aid, inst, qty, memo, cash=cash_part + in_lieu)
        self.cancel(orders, f"canceled: {inst.symbol} {describe(a).lower()}")
        await self.deactivate(inst)
        if missing:
            self.a.note = f"{a.new_symbol} isn't listed here: its shares were valued at $0"

    @staticmethod
    def _stock_cost(
        total_cost: Decimal,
        cash_part: Decimal,
        new_exact: Decimal,
        target_price: Decimal | None,
        ccy: str,
    ) -> Decimal:
        """How much of the cost basis carries over to the new shares (the rest goes with
        the cash): by market value when the acquirer's price is known, otherwise the cash
        is treated as a return of cost first."""
        if new_exact == 0:
            return Decimal(0)
        if cash_part == 0:
            return total_cost
        if target_price:
            stock_value = new_exact * target_price
            total = stock_value + cash_part
            if total:
                return cash_round(total_cost * stock_value / total, ccy)
        if abs(cash_part) < abs(total_cost):
            return total_cost - cash_part
        return Decimal(0)

    def _carry_lots(
        self,
        account_id: str,
        lots: list[PositionLot],
        target: Instrument,
        rate: Decimal,
        cost: Decimal,
        qty: Decimal,
        ccy: str,
    ) -> list[PositionLot]:
        """New lots in ``target``: same opening dates (holding period carries over), the
        given total ``cost`` split by quantity."""
        out: list[PositionLot] = []
        left = cost
        for i, lot in enumerate(lots):
            part = left if i == len(lots) - 1 else cash_round(cost * lot.qty / qty, ccy)
            left -= part
            new = PositionLot(
                account_id=account_id,
                instrument_id=target.id,
                fill_id=self.a.id[:36],
                opened_at=lot.opened_at,
                qty=(lot.qty * rate).quantize(QTY_STEP),
                cost=part,
            )
            self.s.add(new)
            out.append(new)
        return out

    # ------------------------------------------------------------------ spin-offs

    async def spin_off(self) -> None:
        a = self.a
        inst = await self.instrument(a.symbol)
        if inst is None:
            self.skip(f"{a.symbol} isn't listed here")
            return
        target = await self.instrument(a.new_symbol)
        if target is None or target.id == inst.id or not a.rate:
            self.skip(f"{a.new_symbol or 'the new company'} isn't listed here")
            return
        r = a.rate
        holders = await self.holders(inst.id, self.start)
        await self.lock(holders)
        sp, tp = self.price(inst.id), self.price(target.id)
        for aid in holders:
            ccy = self._accounts[aid].base_currency
            lots = await self.lots(aid, inst.id, self.start)
            qty = sum((lot.qty for lot in lots), Decimal(0))
            new_exact = qty * r
            # Split the cost basis by market value (parent vs. new company).
            share = (
                (tp * new_exact) / (sp * qty + tp * new_exact)
                if sp and tp and sp * qty + tp * new_exact
                else Decimal(0)
            )
            new_lots = []
            for lot in lots:
                moved = cash_round(lot.cost * share, ccy)
                lot.cost -= moved
                new = PositionLot(
                    account_id=aid,
                    instrument_id=target.id,
                    fill_id=a.id[:36],
                    opened_at=lot.opened_at,
                    qty=(lot.qty * r).quantize(QTY_STEP),
                    cost=moved,
                )
                self.s.add(new)
                new_lots.append(new)
            await self.s.flush()
            frac, in_lieu, frac_cost = await self.fraction_in_lieu(aid, target, new_lots, tp)
            got = (new_exact - frac).quantize(QTY_STEP)
            memo = f"{inst.symbol} spin-off: received {fmt(got)} {target.symbol} for {fmt(qty)}"
            if share:
                memo += f"; {fmt((share * 100).quantize(Decimal('0.01')))}% of the cost basis moved"
            else:
                memo += f"; no prices to split the cost basis, so {target.symbol} starts at $0"
            realized = Decimal(0)
            if frac:
                memo += f"; cash in lieu {money(in_lieu)}"
                realized = self.post_cash(aid, target, in_lieu, frac_cost, "spin_off", memo)
            await self.sync_position(aid, inst.id)
            await self.sync_position(aid, target.id, realized)
            self.entry(aid, inst, qty, memo, cash=in_lieu)

    # ------------------------------------------------------------------ delistings

    async def worthless(self) -> None:
        a = self.a
        inst = await self.instrument(a.symbol)
        if inst is None:
            self.skip(f"{a.symbol} isn't listed here")
            return
        holders = await self.holders(inst.id, None)
        orders = await self.pending_orders(inst.id, None)
        await self.lock([*holders, *(o.account_id for o in orders)])
        for aid in holders:
            lots = await self.lots(aid, inst.id, None)
            qty = sum((lot.qty for lot in lots), Decimal(0))
            cost = sum((lot.cost for lot in lots), Decimal(0))
            for lot in lots:
                await self.s.delete(lot)
            memo = f"{inst.symbol} removed as worthless: {fmt(qty)} shares written off"
            self.post_cash(aid, inst, Decimal(0), cost, "delisted", memo)
            await self.sync_position(aid, inst.id)
            self.entry(aid, inst, qty, memo)
        self.cancel(orders, f"canceled: {inst.symbol} was delisted")
        await self.deactivate(inst)


async def apply_action(
    session: AsyncSession, action: CorporateAction, now: datetime, price_for: PriceFor
) -> Outcome:
    """Apply one announcement. Caller commits."""
    return await Applier(session, action, now, price_for).run()


async def pay_dividends(session: AsyncSession, today: date, now: datetime) -> set[str]:
    """Pay (or charge, for shorts) dividends whose payable date has come. Caller commits.
    Returns the accounts paid."""
    entries = list(
        (
            await session.execute(
                select(CorporateActionEntry)
                .where(
                    CorporateActionEntry.status == EntryStatus.PENDING,
                    CorporateActionEntry.pay_date <= today,
                )
                .order_by(CorporateActionEntry.account_id)
            )
        )
        .scalars()
        .unique()
    )
    accounts: dict[str, Account] = {}
    for aid in sorted({e.account_id for e in entries}):
        accounts[aid] = await lock_account(session, aid)
    for e in entries:
        await session.refresh(e)
        if e.status is not EntryStatus.PENDING:
            continue
        sym = e.instrument.symbol
        memo = (
            f"{sym} dividend paid: {money(e.cash)}"
            if e.cash > 0
            else f"{sym} dividend charged on a short position: {money(-e.cash)}"
        )
        post(
            session,
            e.account_id,
            accounts[e.account_id].base_currency,
            [Leg(LedgerAccount.CASH, e.cash), Leg(LedgerAccount.RECEIVABLE, -e.cash)],
            "dividend",
            now,
            instrument_id=e.instrument_id,
            memo=memo,
        )
        e.status, e.paid_at = EntryStatus.PAID, now
    return set(accounts)
