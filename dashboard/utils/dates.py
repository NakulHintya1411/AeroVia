"""Showing stored (UTC) timestamps in Indian Standard Time.

IST is UTC+5:30 with no daylight saving, so a fixed offset is exact (and avoids
needing the tzdata package for zoneinfo on Windows).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

IST = timezone(timedelta(hours=5, minutes=30), "IST")


def to_ist(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:  # stored values are UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def fmt_date(dt: Optional[datetime], year: bool = True) -> str:
    """e.g. 18 Jan 2027 — the calendar date in India."""
    local = to_ist(dt)
    if local is None:
        return "—"
    return local.strftime("%d %b %Y" if year else "%d %b")
