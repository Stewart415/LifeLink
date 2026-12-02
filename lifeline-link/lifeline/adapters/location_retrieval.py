"""Beta Location Retrieval adapter (sandbox follows CAMARA Location Retrieval 0.5.0).

POST /location-retrieval/retrieve  body {"device": {"phoneNumber": "+61…"}, "maxAge"?, "maxSurface"?}
- Returns an AREA (CIRCLE with center+radius, or POLYGON with boundary), never a point.
- Sandbox: fixed Melbourne CBD sample data for any normal number; lastLocationTime is always
  the request time, so success never shows a stale fix (staleness comes from the max-age 422
  or the simulator).
- Trigger numbers: +61400002001 polygon, +61400000403 -> 403, +61400000404 -> 404,
  +61400004221..4224 -> the 422s (mapping per code not confirmed).
- Any extra top-level field returns 400; maxAge (s) / maxSurface (m², >=1) must be integers.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from ..errors import parse_errors
from ..models import LatLon, LocationArea, LocationResult, Source
from ..phone import normalise, to_e164
from ..timeutil import parse_iso, utcnow
from .base import ApiRequest, Transport

API = "location_retrieval"
PATH = "/location-retrieval/retrieve"


def parse_area(d: dict[str, Any]) -> LocationArea:
    kind = str(d.get("areaType", "")).upper()
    if kind == "CIRCLE":
        c = d["center"]
        return LocationArea("CIRCLE", center=LatLon(float(c["latitude"]), float(c["longitude"])),
                            radius_m=float(d["radius"]))
    if kind == "POLYGON":
        pts = tuple(LatLon(float(p["latitude"]), float(p["longitude"])) for p in d["boundary"])
        return LocationArea("POLYGON", boundary=pts)   # not closed: first != last
    raise ValueError(f"Unsupported areaType {kind!r}")


def parse_retrieval_response(msisdn: str, status: int, body: Any, source: Source, now: datetime) -> LocationResult:
    if status == 200 and isinstance(body, dict) and "area" in body:
        try:
            return LocationResult(normalise(msisdn), parse_area(body["area"]),
                                  parse_iso(body["lastLocationTime"]) if body.get("lastLocationTime") else None,
                                  now, source)
        except (KeyError, ValueError) as e:
            body = {"code": "INVALID_RESPONSE", "message": f"Could not parse area: {e}"}
    err = parse_errors(API, status, body)[0]
    return LocationResult(normalise(msisdn), None, None, now, source, error=err)


class LocationRetrievalClient:
    def __init__(self, transport: Transport, clock: Callable[[], datetime] = utcnow):
        self.transport = transport
        self.clock = clock

    def retrieve(self, msisdn: str, max_age_s: int | None = None, max_surface_m2: int | None = None) -> LocationResult:
        body: dict[str, Any] = {"device": {"phoneNumber": to_e164(msisdn)}}
        if max_age_s is not None:
            body["maxAge"] = int(max_age_s)
        if max_surface_m2 is not None:
            body["maxSurface"] = max(1, int(max_surface_m2))
        resp = self.transport.send(ApiRequest(API, "POST", PATH, body=body))
        return parse_retrieval_response(msisdn, resp.status, resp.body, self.transport.source, self.clock())

    def retrieve_with_fallback(self, msisdn: str, max_surface_m2: int) -> tuple[LocationResult, bool]:
        """Ask for a tight area first; on UNABLE_TO_FULFILL_MAX_SURFACE retry without the limit.
        Returns (result, coarse) where coarse=True means the tight request couldn't be met."""
        first = self.retrieve(msisdn, max_surface_m2=max_surface_m2)
        if first.error and first.error.code == "UNABLE_TO_FULFILL_MAX_SURFACE":
            return self.retrieve(msisdn), True
        return first, False
