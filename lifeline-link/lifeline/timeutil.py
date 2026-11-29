"""Timestamp parsing for the three formats the APIs use.

- Loss of Connectivity / Network Availability wrapper: epoch milliseconds
  (keys differ: "timeStamp" vs "timestamp").
- Network Availability outage records: "2026-11-26 14:15:06 Australia/Sydney"
  (zone name, not an offset; Sydney is UTC+11 in November, Brisbane is UTC+10 all year).
- Location APIs: ISO 8601 with Z, e.g. "2026-11-21T07:57:28.352Z".
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
DISPLAY_TZ = ZoneInfo("Australia/Brisbane")


def utcnow() -> datetime:
    return datetime.now(UTC)


def from_epoch_ms(ms: int | float) -> datetime:
    return datetime.fromtimestamp(float(ms) / 1000.0, tz=UTC)


def to_epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_named_tz(value: str) -> datetime:
    """'2026-11-26 14:15:06 Australia/Sydney' -> aware UTC datetime."""
    stamp, zone = value.strip().rsplit(" ", 1)
    naive = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    return naive.replace(tzinfo=ZoneInfo(zone)).astimezone(UTC)


def format_named_tz(dt: datetime, zone: str = "Australia/Sydney") -> str:
    return dt.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M:%S") + f" {zone}"


def local(dt: datetime | None, fmt: str = "%H:%M:%S") -> str:
    if dt is None:
        return "—"
    return dt.astimezone(DISPLAY_TZ).strftime(fmt)
