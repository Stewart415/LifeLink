"""Network Availability adapter.

What it really is: planned/unplanned 4G/5G OUTAGES looked up by suburb + state + postcode.
It is NOT coverage or signal strength, and it does not predict blackspots.

Observed sandbox behaviour:
- Response buckets: past, current, near_future, far_future.
- Outage times: "YYYY-MM-DD HH:MM:SS Australia/Sydney"; duration in seconds.
- Only the sandbox's example locations return data (e.g. Penrith NSW 2750). Anything else
  returns four EMPTY lists, indistinguishable from "no outage". So an empty result is
  reported as NONE_LISTED with a caveat, never as "network healthy".
- Suburb must be URL-encoded (spaces -> %20), handled by LiveTransport.
- An unplanned ("current") record hasn't been captured yet; it's parsed defensively with
  the same fields as the planned record.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from ..errors import parse_errors
from ..models import AreaQuery, AvailabilityResult, Outage, OutageStatus, Source
from ..timeutil import from_epoch_ms, parse_named_tz, utcnow
from .base import ApiRequest, Transport

API = "network_availability"
PATH = "/network-availability/v1/status"
BUCKETS = ("past", "current", "near_future", "far_future")

NONE_LISTED_NOTE = ("No outage listed. The feed can lag behind reality, and the sandbox returns empty lists "
                    "for unsupported locations, so this is not proof the network is healthy.")


def _ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return parse_named_tz(str(value))
    except (ValueError, KeyError):
        return None


def parse_outage(rec: dict[str, Any], bucket: str, fallback: AreaQuery) -> Outage:
    return Outage(
        area=AreaQuery(rec.get("suburb", fallback.suburb), rec.get("state", fallback.state),
                       str(rec.get("postcode", fallback.postcode))),
        start=_ts(rec.get("start_timestamp")),
        end=_ts(rec.get("end_timestamp")),
        duration_s=int(rec["duration"]) if rec.get("duration") is not None else None,
        root_cause=rec.get("root_cause"),
        description=rec.get("description"),
        is_planned=rec.get("is_planned"),
        technology=rec.get("technology"),
        bucket=bucket,
    )


def derive_status(outages: list[Outage], now: datetime) -> OutageStatus:
    active = [o for o in outages if o.bucket == "current" or (o.bucket != "past" and o.active_at(now))]
    if active:
        return OutageStatus.CURRENT_PLANNED if all(o.is_planned for o in active) else OutageStatus.CURRENT_UNPLANNED
    if any(o.bucket in ("near_future", "far_future") for o in outages):
        return OutageStatus.PLANNED_UPCOMING
    return OutageStatus.NONE_LISTED


def parse_status_response(query: AreaQuery, status: int, body: Any, source: Source, now: datetime) -> AvailabilityResult:
    if status != 200 or not isinstance(body, dict) or not any(b in body for b in BUCKETS):
        err = parse_errors(API, status, body)[0]
        return AvailabilityResult(query, OutageStatus.UNKNOWN, [], None, source, error=err,
                                  note="Outage status unknown: " + err.message)
    outages = [parse_outage(rec, b, query) for b in BUCKETS for rec in (body.get(b) or [])]
    as_of = from_epoch_ms(body["timestamp"]) if body.get("timestamp") else None   # note: "timestamp", not "timeStamp"
    st = derive_status(outages, now)
    return AvailabilityResult(query, st, outages, as_of, source,
                              note=NONE_LISTED_NOTE if st is OutageStatus.NONE_LISTED else None)


class AvailabilityClient:
    def __init__(self, transport: Transport, clock: Callable[[], datetime] = utcnow):
        self.transport = transport
        self.clock = clock

    def status(self, query: AreaQuery) -> AvailabilityResult:
        # Param names: "suburb" confirmed by an error message; "state"/"postcode" taken from the
        # portal's field labels. TODO: confirm exact names in the Params tab.
        req = ApiRequest(API, "GET", PATH, params={"suburb": query.suburb.strip(), "state": query.state.strip().upper(),   # sandbox rejects "sa", accepts "SA"
                                                    "postcode": query.postcode})
        resp = self.transport.send(req)
        return parse_status_response(query, resp.status, resp.body, self.transport.source, self.clock())
