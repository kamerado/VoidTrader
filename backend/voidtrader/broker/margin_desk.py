"""The margin desk: watches every margin account the way a broker's risk team does.

* **Maintenance calls** — equity below the maintenance requirement. You get
  ``maint_call_days`` trading days to deposit or reduce positions; if equity falls below
  ``liquidation_pct`` of the requirement, positions are sold at once.
* **Reg-T calls** — at the close, an account that opened positions today with intraday
  leverage and still needs more than 50% initial margin overnight gets ``regt_call_days``.
* **Liquidation** — cancels the account's working orders and sends market orders closing
  the positions that free the most margin, until the call is covered (+10% buffer).
* **Financing** — once a day: interest on borrowed cash and borrow fees on short positions.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.broker import oms
from voidtrader.broker.accounts import open_margin_calls
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.execution import close_order, lock_account
from voidtrader.broker.ledger import Leg, cash_round, post
from voidtrader.broker.margin import (
    borrow_rate,
    daily_charge,
    initial,
    maintenance,
    ny_date,
    start_of_ny_day,
)
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    AccountType,
    Fill,
    LedgerAccount,
    MarginCall,
    MarginCallKind,
    MarginCallStatus,
    Order,
    OrderStatus,
    OrderType,
    Position,
    PositionEffect,
    Side,
    TimeInForce,
)
from voidtrader.broker.notify import publish_account_changed, publish_margin_event, publish_order
from voidtrader.broker.risk import Assessment, assess
from voidtrader.broker.sessions import CALENDAR_ASSETS, session_state, uses_calendar
from voidtrader.core.clock import Clock
from voidtrader.core.ids import new_id
from voidtrader.markets.calendar import SessionState, add_trading_days, trading_day
from voidtrader.refdata.models import AssetClass, Instrument

log = logging.getLogger(__name__)

LIQUIDATION_BUFFER = Decimal("1.1")
LIQUIDATION_RETRY_SECONDS = 60.0


def _money(x: Decimal) -> str:
    return f"${x:,.2f}"


class MarginDesk:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        redis: Redis | None,
        cfg: BrokerConfig,
        clock: Clock,
        quote_for: Callable[[str], QuoteView | None],
        on_order_notice: Callable[[str], None] = lambda _id: None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.redis = redis
        self.cfg = cfg
        self.clock = clock
        self.quote_for = quote_for
        self.on_order_notice = on_order_notice
        self._last_liquidation: dict[str, datetime] = {}

    # ------------------------------------------------------------------ helpers

    async def _margin_account_ids(self) -> list[str]:
        async with self.sessionmaker() as s:
            stmt = select(Account.id).where(Account.type == AccountType.MARGIN)
            return list((await s.execute(stmt)).scalars())

    async def _assess(self, s: AsyncSession, acct: Account) -> Assessment:
        ids = (
            await s.execute(select(Position.instrument_id).where(Position.account_id == acct.id))
        ).scalars()
        quotes = {iid: q for iid in ids if (q := self.quote_for(iid)) is not None}
        if session_state(AssetClass.EQUITY, self.clock.now()) is not SessionState.REGULAR:
            # Outside regular hours stock quotes are thin and often one-sided; like real
            # brokers, judge margin on the last trade (the close) until the open.
            stocks = {
                p.instrument_id
                for p in (
                    await s.execute(select(Position).where(Position.account_id == acct.id))
                ).scalars()
                if uses_calendar(p.instrument.asset_class)
            }
            quotes = {
                iid: QuoteView(q.last, q.last, q.last, q.quote_ts)
                if iid in stocks and q.last is not None
                else q
                for iid, q in quotes.items()
            }
        return await assess(s, acct, quotes, self.cfg)

    # ------------------------------------------------------------------ calls

    async def check(self) -> None:
        """Run every few seconds: issue, clear and enforce margin calls."""
        for account_id in await self._margin_account_ids():
            try:
                await self.check_account(account_id)
            except Exception:
                log.exception("margin check failed for account %s", account_id)

    async def check_account(self, account_id: str) -> None:
        now = self.clock.now()
        rules = self.cfg.margin
        events: list[tuple[str, str]] = []
        canceled: list[Order] = []
        placed: list[Order] = []
        async with self.sessionmaker() as s:
            acct = await lock_account(s, account_id)
            a = await self._assess(s, acct)
            calls = await open_margin_calls(s, acct.id)
            maint = a.exposure.maintenance
            liquidate: tuple[MarginCall, Decimal] | None = None

            mcall = next((c for c in calls if c.kind is MarginCallKind.MAINTENANCE), None)
            if a.positions and a.equity < maint:
                deficit = cash_round(maint - a.equity, acct.base_currency)
                if mcall is None:
                    due = add_trading_days(ny_date(now).date(), rules.maint_call_days).close
                    mcall = MarginCall(
                        account_id=acct.id,
                        kind=MarginCallKind.MAINTENANCE,
                        amount=deficit,
                        issued_at=now,
                        due_at=due,
                    )
                    s.add(mcall)
                    events.append(
                        (
                            "call",
                            f"Margin call: equity {_money(a.equity)} is below the maintenance "
                            f"requirement {_money(maint)}. Deposit {_money(deficit)} or reduce "
                            f"positions by {ny_date(due):%a %b %d %H:%M} ET.",
                        )
                    )
                else:
                    mcall.amount = deficit
                if a.equity < maint * rules.liquidation_pct / 100 or now >= mcall.due_at:
                    liquidate = (mcall, maint - a.equity)
            elif mcall is not None:
                mcall.status, mcall.resolved_at = MarginCallStatus.MET, now
                events.append(("met", "Margin call met: equity is back above maintenance."))

            for call in calls:
                if call.kind is not MarginCallKind.REGT:
                    continue
                deficit = a.exposure.initial - a.equity
                if deficit <= 0:
                    call.status, call.resolved_at = MarginCallStatus.MET, now
                    events.append(("met", "Reg-T call met."))
                elif now >= call.due_at and liquidate is None:
                    liquidate = (call, deficit)

            if liquidate is not None and await self._may_liquidate(s, acct.id, now):
                call, deficit = liquidate
                canceled, placed = await self._liquidate(s, acct, a, call, deficit, now)
                if placed:
                    names = ", ".join(f"{o.qty} {o.instrument.symbol}" for o in placed)
                    events.append(
                        ("liquidation", f"Margin call not met: closing {names} at market.")
                    )
            await s.commit()
            for o in (*canceled, *placed):
                await publish_order(self.redis, o)
                self.on_order_notice(o.id)
        for kind, message in events:
            log.info("account %s margin %s: %s", account_id, kind, message)
            await publish_margin_event(self.redis, account_id, kind, message)
        if events:
            await publish_account_changed(self.redis, account_id)

    async def _may_liquidate(self, s: AsyncSession, account_id: str, now: datetime) -> bool:
        """Not while earlier liquidation orders are still working, nor more than once a
        minute (e.g. orders rejected for lack of fresh prices)."""
        last = self._last_liquidation.get(account_id)
        if last is not None and (now - last).total_seconds() < LIQUIDATION_RETRY_SECONDS:
            return False
        working = (
            await s.execute(
                select(Order.id)
                .where(
                    Order.account_id == account_id,
                    Order.source == "system",
                    Order.status.in_(PENDING_STATUSES),
                )
                .limit(1)
            )
        ).first()
        return working is None

    async def _liquidate(
        self,
        s: AsyncSession,
        acct: Account,
        a: Assessment,
        call: MarginCall,
        deficit: Decimal,
        now: datetime,
    ) -> tuple[list[Order], list[Order]]:
        self._last_liquidation[acct.id] = now
        rules = self.cfg.margin
        pending = (
            (
                await s.execute(
                    select(Order).where(
                        Order.account_id == acct.id, Order.status.in_(PENDING_STATUSES)
                    )
                )
            )
            .scalars()
            .all()
        )
        for o in pending:
            close_order(s, o, OrderStatus.CANCELED, now, "canceled for margin call liquidation")

        need_fn = maintenance if call.kind is MarginCallKind.MAINTENANCE else initial
        everything = a.equity <= 0
        remaining = deficit * LIQUIDATION_BUFFER
        plan: list[tuple[Position, Decimal]] = []
        ranked = []
        for pv in a.positions:
            p = pv.position
            price = pv.price if pv.price is not None else abs(p.cost_basis / p.qty)
            ranked.append((need_fn(p.instrument, p.qty, price, rules), p, price))
        ranked.sort(key=lambda r: r[0], reverse=True)
        for need, p, _price in ranked:
            if not everything and remaining <= 0:
                break
            size = abs(p.qty)
            per_unit = need / size  # margin freed per unit closed
            if everything or per_unit * size <= remaining:
                qty = size
            else:
                lot = p.instrument.lot_size
                qty = min(size, (remaining / per_unit / lot).to_integral_value(ROUND_CEILING) * lot)
            remaining -= per_unit * qty
            plan.append((p, qty))

        call.status, call.resolved_at = MarginCallStatus.LIQUIDATED, now
        placed = []
        for p, qty in plan:
            order_req = oms.OrderRequest(
                account_id=acct.id,
                instrument_id=p.instrument_id,
                side=Side.SELL if p.qty > 0 else Side.BUY,
                type=OrderType.MARKET,
                qty=qty,
                tif=TimeInForce.DAY,
                client_order_id=f"liq-{new_id()}",
                source="system",
                liquidation=True,
            )
            quote = self.quote_for(p.instrument_id)
            try:
                order, _ = await oms.place_order(s, order_req, quote, now, self.cfg)
            except oms.OrderRejected as exc:  # pragma: no cover - liquidation skips checks
                log.warning("liquidation order rejected: %s", exc)
                continue
            placed.append(order)
        return list(pending), placed

    # ------------------------------------------------------------------ daily

    async def daily(self) -> None:
        """Run every minute: daily financing charges, and the Reg-T check at the close."""
        now = self.clock.now()
        for account_id in await self._margin_account_ids():
            try:
                await self.accrue(account_id, now)
                await self.close_check(account_id, now)
            except Exception:
                log.exception("daily margin job failed for account %s", account_id)

    async def accrue(self, account_id: str, now: datetime) -> None:
        """Charge interest on borrowed cash and borrow fees on shorts for every day since
        the last charge (balances as of now stand in for the missed days)."""
        today = ny_date(now).date()
        rules = self.cfg.margin
        async with self.sessionmaker() as s:
            acct = await lock_account(s, account_id)
            last = acct.settings.get("accrued_through")
            if last is None:
                acct.settings = {**acct.settings, "accrued_through": today.isoformat()}
                await s.commit()
                return
            days = (today - date.fromisoformat(last)).days
            if days <= 0:
                await s.commit()
                return
            a = await self._assess(s, acct)
            ccy = acct.base_currency
            charged = False
            debit = max(Decimal(0), -a.cash)
            interest = cash_round(daily_charge(debit, rules.margin_rate, days), ccy)
            if interest > 0:
                post(
                    s,
                    acct.id,
                    ccy,
                    [Leg(LedgerAccount.CASH, -interest), Leg(LedgerAccount.FINANCING, interest)],
                    "interest",
                    now,
                    memo=f"margin interest: {days}d on {_money(debit)} at {rules.margin_rate}%",
                )
                charged = True
            for pv in a.positions:
                p = pv.position
                if p.qty >= 0:
                    continue
                value = abs(pv.market_value if pv.market_value is not None else p.cost_basis)
                rate = borrow_rate(p.instrument, rules)
                fee = cash_round(daily_charge(value, rate, days), ccy)
                if fee <= 0:
                    continue
                post(
                    s,
                    acct.id,
                    ccy,
                    [Leg(LedgerAccount.CASH, -fee), Leg(LedgerAccount.FINANCING, fee)],
                    "borrow_fee",
                    now,
                    instrument_id=p.instrument_id,
                    memo=f"borrow fee {p.instrument.symbol}: {days}d on {_money(value)} at {rate}%",
                )
                charged = True
            acct.settings = {**acct.settings, "accrued_through": today.isoformat()}
            await s.commit()
        if charged:
            await publish_account_changed(self.redis, account_id)

    async def close_check(self, account_id: str, now: datetime) -> None:
        """After the stock close: positions opened today with intraday leverage must fit
        Reg-T's 50% overnight, or a Reg-T call is issued."""
        today = ny_date(now).date()
        td = trading_day(today)
        if td is None or now < td.close:
            return
        message = None
        async with self.sessionmaker() as s:
            acct = await lock_account(s, account_id)
            if acct.settings.get("regt_checked") == today.isoformat():
                await s.commit()
                return
            acct.settings = {**acct.settings, "regt_checked": today.isoformat()}
            stocks = (
                await s.execute(
                    select(Fill.id)
                    .join(Instrument, Instrument.id == Fill.instrument_id)
                    .where(
                        Fill.account_id == acct.id,
                        Fill.ts >= start_of_ny_day(now),
                        Fill.position_effect.in_((PositionEffect.OPEN, PositionEffect.BOTH)),
                        Instrument.asset_class.in_(CALENDAR_ASSETS),
                    )
                    .limit(1)
                )
            ).first()
            if stocks:
                a = await self._assess(s, acct)
                deficit = cash_round(a.exposure.initial - a.equity, acct.base_currency)
                existing = [
                    c for c in await open_margin_calls(s, acct.id) if c.kind is MarginCallKind.REGT
                ]
                if deficit > 0 and not existing:
                    due = add_trading_days(today, self.cfg.margin.regt_call_days).close
                    s.add(
                        MarginCall(
                            account_id=acct.id,
                            kind=MarginCallKind.REGT,
                            amount=deficit,
                            issued_at=now,
                            due_at=due,
                        )
                    )
                    message = (
                        f"Reg-T call: positions held overnight need {_money(a.exposure.initial)}"
                        f" (50%) but equity is {_money(a.equity)}. Deposit {_money(deficit)} or "
                        f"reduce positions by {ny_date(due):%a %b %d %H:%M} ET."
                    )
            await s.commit()
        if message:
            await publish_margin_event(self.redis, account_id, "call", message)
            await publish_account_changed(self.redis, account_id)
