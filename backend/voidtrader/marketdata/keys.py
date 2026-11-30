"""Redis key and channel names shared by the worker (producer) and API (consumer)."""

from __future__ import annotations

from voidtrader.marketdata.types import Timeframe

CONTROL_CHANNEL = "md:control"  # "reconcile" → worker re-reads what to stream
STATUS_CHANNEL = "md:status"  # FeedStatus JSON on every change
WANT_TTL_SECONDS = 60  # interest keys expire unless refreshed by a viewer
STATUS_TTL_SECONDS = 20


def snapshot_key(instrument_id: str) -> str:
    return f"md:snap:{instrument_id}"


def quote_channel(instrument_id: str) -> str:
    return f"md:quote:{instrument_id}"


def bar_channel(instrument_id: str, tf: Timeframe) -> str:
    return f"md:bar:{instrument_id}:{tf.value}"


def want_key(instrument_id: str) -> str:
    return f"md:want:{instrument_id}"


WANT_PATTERN = "md:want:*"


def status_key(source: str) -> str:
    return f"md:status:{source}"


STATUS_PATTERN = "md:status:*"
