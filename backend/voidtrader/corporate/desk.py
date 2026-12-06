"""The corporate-actions desk (runs in the market-data worker, next to the fill engine).

Every minute: refresh announcements from the provider (every few hours), apply those
whose ex/effective date has come — normally just after midnight New York, before
pre-market trading — and pay dividends that are due.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.broker.margin import ny_date
from voidtrader.broker.notify import publish_account_changed, publish_corporate_event
from voidtrader.core.clock import Clock
from voidtrader.corporate.alpaca import ActionSource, ActionSpec
from voidtrader.corporate.apply import Outcome, PriceFor, apply_action, ex_start, pay_dividends
from voidtrader.corporate.models import ActionStatus, ActionType, CorporateAction
from voidtrader.refdata.models import Instrument
from voidtrader.refdata.seed import US_EQUITY_EXCHANGES

log = logging.getLogger(__name__)

LOOKBACK_DAYS = 7
LOOKAHEAD_DAYS = 45
SYNC_EVERY = timedelta(hours=6)
RETRY_SYNC = timedelta(minutes=30)
SPLIT_TYPES = (ActionType.FORWARD_SPLIT, ActionType.REVERSE_SPLIT, ActionType.STOCK_DIVIDEND)

#: Same-day order: renames first (so later events find the new ticker), then share-count
#: changes, then cash, then events that remove the security.
_PRIORITY = {
    ActionType.NAME_CHANGE: 0,
    ActionType.FORWARD_SPLIT: 1,
    ActionType.REVERSE_SPLIT: 1,
    ActionType.STOCK_DIVIDEND: 1,
    ActionType.CASH_DIVIDEND: 2,
    ActionType.SPIN_OFF: 3,
    ActionType.STOCK_MERGER: 4,
    ActionType.STOCK_AND_CASH_MERGER: 4,
    ActionType.CASH_MERGER: 4,
    ActionType.WORTHLESS: 5,
}

_FIELDS = (
    "type",
    "symbol",
    "effective_date",
    "record_date",
    "payable_date",
    "rate",
    "cash",
    "new_symbol",
    "special",
)


async def store_specs(session: AsyncSession, specs: Sequence[ActionSpec]) -> int:
    """Save announcements for securities we list (insert, or refresh pending ones).
    Returns how many were new."""
    symbols = sorted({s.symbol for s in specs})
    known: set[str] = set()
    for i in range(0, len(symbols), 500):
        chunk = symbols[i : i + 500]
        known |= set(
            (
                await session.execute(
                    select(Instrument.symbol).where(
                        Instrument.symbol.in_(chunk),
                        Instrument.exchange_code.in_(US_EQUITY_EXCHANGES),
                    )
                )
            ).scalars()
        )
    added = 0
    for spec in specs:
        if spec.symbol not in known:
            continue
        row = await session.get(CorporateAction, spec.id)
        values = {k: getattr(spec, k) for k in _FIELDS}
        if row is None:
            session.add(CorporateAction(id=spec.id, **values))
            added += 1
        elif row.status is ActionStatus.PENDING:
            for k, v in values.items():
                setattr(row, k, v)
    await session.commit()
    return added


class CorporateActionDesk:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        redis: Redis | None,
        clock: Clock,
        source: ActionSource | None,
        price_for: PriceFor,
        on_order_notice: Callable[[str], None] = lambda _id: None,
        on_price_adjust: Callable[[str, datetime, Decimal], None] = lambda *_: None,
        on_instrument_changed: Callable[[str], None] = lambda _id: None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.redis = redis
        self.clock = clock
        self.source = source
        self.price_for = price_for
        self.on_order_notice = on_order_notice
        self.on_price_adjust = on_price_adjust
        self.on_instrument_changed = on_instrument_changed
        self._next_sync: datetime | None = None

    async def sync(self) -> int:
        if self.source is None:
            return 0
        today = ny_date(self.clock.now()).date()
        specs = await self.source.fetch(
            today - timedelta(days=LOOKBACK_DAYS), today + timedelta(days=LOOKAHEAD_DAYS)
        )
        async with self.sessionmaker() as s:
            added = await store_specs(s, specs)
        log.info("corporate actions: %d announcements, %d new", len(specs), added)
        return added

    async def tick(self) -> None:
        now = self.clock.now()
        if self.source is not None and (self._next_sync is None or now >= self._next_sync):
            try:
                await self.sync()
                self._next_sync = now + SYNC_EVERY
            except Exception as exc:
                log.warning("corporate actions sync failed: %s", exc)
                self._next_sync = now + RETRY_SYNC
        await self.apply_due()
        await self.pay_due()

    async def load_adjustments(self) -> None:
        """After a restart: re-register today's split price adjustments."""
        today = ny_date(self.clock.now()).date()
        async with self.sessionmaker() as s:
            rows = (
                await s.execute(
                    select(CorporateAction).where(
                        CorporateAction.status == ActionStatus.APPLIED,
                        CorporateAction.effective_date == today,
                        CorporateAction.type.in_(SPLIT_TYPES),
                    )
                )
            ).scalars()
            for a in rows:
                inst = (
                    await s.execute(
                        select(Instrument.id).where(
                            Instrument.symbol == a.symbol,
                            Instrument.exchange_code.in_(US_EQUITY_EXCHANGES),
                        )
                    )
                ).scalar()
                if inst and a.rate:
                    self.on_price_adjust(inst, ex_start(today), 1 / a.rate)

    async def apply_due(self) -> int:
        now = self.clock.now()
        today = ny_date(now).date()
        async with self.sessionmaker() as s:
            rows = (
                await s.execute(
                    select(CorporateAction).where(
                        CorporateAction.status == ActionStatus.PENDING,
                        CorporateAction.effective_date <= today,
                    )
                )
            ).scalars()
            due = sorted(
                ((a.effective_date, _PRIORITY[a.type], a.id) for a in rows),
            )
        applied = 0
        for when, _prio, action_id in due:
            try:
                outcome = await self._apply_one(action_id, now)
            except Exception as exc:
                log.exception("corporate action %s failed", action_id)
                async with self.sessionmaker() as s:
                    a = await s.get(CorporateAction, action_id)
                    if a is not None and a.status is ActionStatus.PENDING:
                        a.status, a.note = ActionStatus.SKIPPED, f"failed: {exc}"[:200]
                        await s.commit()
                continue
            if outcome is not None:
                applied += 1
                await self._after(outcome, when == today)
        return applied

    async def _apply_one(self, action_id: str, now: datetime) -> Outcome | None:
        async with self.sessionmaker() as s:
            a = await s.get(CorporateAction, action_id, with_for_update=True)
            if a is None or a.status is not ActionStatus.PENDING:
                return None
            outcome = await apply_action(s, a, now, self.price_for)
            # Thousands of announcements a month: only log the ones that touched something.
            level = logging.INFO if outcome.accounts or outcome.instruments else logging.DEBUG
            log.log(
                level,
                "corporate action %s %s %s: %s (%d accounts)",
                a.effective_date,
                a.symbol,
                a.type.value,
                a.status.value,
                len(outcome.accounts),
            )
            await s.commit()
            return outcome

    async def _after(self, outcome: Outcome, today: bool) -> None:
        if outcome.price_adjust is not None and today:
            self.on_price_adjust(*outcome.price_adjust)
        for iid in outcome.instruments:
            self.on_instrument_changed(iid)
        for oid in outcome.orders:
            self.on_order_notice(oid)
        for aid in outcome.accounts:
            for message in outcome.notices.get(aid, []):
                await publish_corporate_event(self.redis, aid, message)
            await publish_account_changed(self.redis, aid)

    async def pay_due(self) -> set[str]:
        now = self.clock.now()
        async with self.sessionmaker() as s:
            paid = await pay_dividends(s, ny_date(now).date(), now)
            await s.commit()
        for aid in paid:
            await publish_account_changed(self.redis, aid)
        return paid
