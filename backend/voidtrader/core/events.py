"""In-process event bus.

Components communicate by publishing events (QuoteEvent, OrderAccepted, Fill, ...) rather
than calling each other directly. Handlers subscribed to a base class also receive its
subclasses. Dispatch is in subscription order, which keeps replays deterministic.
A failing handler is logged and does not stop the others.
"""

from __future__ import annotations

import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

log = logging.getLogger(__name__)

type Handler[E] = Callable[[E], Awaitable[None] | None]


@dataclass(frozen=True, kw_only=True, slots=True)
class Event:
    """Base class for all events. ``ts`` is the event time in UTC (from a Clock)."""

    ts: datetime


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[type[Event], list[Handler[Any]]] = defaultdict(list)
        self.handler_errors = 0

    def subscribe[E: Event](self, event_type: type[E], handler: Handler[E]) -> Callable[[], None]:
        """Register ``handler`` for ``event_type`` (and subclasses). Returns an unsubscribe fn."""
        self._handlers[event_type].append(handler)

        def unsubscribe() -> None:
            handlers = self._handlers.get(event_type, [])
            if handler in handlers:
                handlers.remove(handler)

        return unsubscribe

    def _handlers_for(self, event: Event) -> list[Handler[Any]]:
        result: list[Handler[Any]] = []
        for cls in type(event).__mro__:
            if cls in self._handlers:
                result.extend(self._handlers[cls])
        return result

    async def publish(self, event: Event) -> None:
        for handler in self._handlers_for(event):
            try:
                outcome = handler(event)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception:
                self.handler_errors += 1
                log.exception("event handler %r failed on %r", handler, event)
