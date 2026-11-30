"""Interval arithmetic for tracking which time ranges of bars we already fetched."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

type Interval = tuple[datetime, datetime]  # [start, end)


def merge(intervals: Iterable[Interval]) -> list[Interval]:
    """Sort and merge overlapping or touching intervals."""
    out: list[Interval] = []
    for start, end in sorted(i for i in intervals if i[0] < i[1]):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def missing(requested: Interval, covered: Iterable[Interval]) -> list[Interval]:
    """Parts of ``requested`` not covered by ``covered``."""
    start, end = requested
    gaps: list[Interval] = []
    cursor = start
    for c_start, c_end in merge(covered):
        if c_end <= cursor:
            continue
        if c_start >= end:
            break
        if c_start > cursor:
            gaps.append((cursor, c_start))
        cursor = max(cursor, c_end)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return gaps
