"""Identifiers. UUIDv7 is time-ordered, so ids sort by creation time and index well."""

from __future__ import annotations

import os
import time
import uuid


def _uuid7_fallback() -> uuid.UUID:
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76  # version 7
    value |= ((rand >> 64) & 0xFFF) << 64  # rand_a (12 bits)
    value |= 0b10 << 62  # RFC 4122 variant
    value |= rand & ((1 << 62) - 1)  # rand_b (62 bits)
    return uuid.UUID(int=value)


def new_id() -> str:
    """New time-ordered unique id as a string."""
    gen = getattr(uuid, "uuid7", None)  # stdlib from Python 3.14
    return str(gen() if gen is not None else _uuid7_fallback())
