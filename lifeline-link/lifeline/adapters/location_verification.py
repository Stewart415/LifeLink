"""Beta Location Verification adapter (closed beta; CAMARA Location Verification shape).

Answers "is this device within this area?" -> TRUE | FALSE | PARTIAL (+ matchRate) | UNKNOWN.
Observed: only PARTIAL carries matchRate; lastLocationTime is the request time; INVALID_AREA
means "the requested area is too small" (there is a minimum size, not yet known).

TODO (not yet seen in the portal): exact endpoint path (screenshot shows ".../verify") and the
request body. The body below follows CAMARA and mirrors Location Retrieval's device format.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from ..errors import parse_errors
from ..models import LatLon, Source, VerificationResult, VerificationVerdict
from ..phone import normalise, to_e164
from ..timeutil import parse_iso, utcnow
from .base import ApiRequest, Transport

API = "location_verification"
PATH = "/location-verification/verify"   # TODO: confirm in the portal Request box


def parse_verification_response(msisdn: str, status: int, body: Any, source: Source) -> VerificationResult:
    if status == 200 and isinstance(body, dict) and "verificationResult" in body:
        raw = str(body["verificationResult"]).upper()
        verdict = VerificationVerdict(raw) if raw in VerificationVerdict.__members__ else VerificationVerdict.UNKNOWN
        mr = body.get("matchRate")
        llt = body.get("lastLocationTime")
        return VerificationResult(normalise(msisdn), verdict, int(mr) if mr is not None else None,
                                  parse_iso(llt) if llt else None, source)
    err = parse_errors(API, status, body)[0]
    return VerificationResult(normalise(msisdn), VerificationVerdict.UNKNOWN, None, None, source, error=err)


class LocationVerificationClient:
    def __init__(self, transport: Transport, clock: Callable[[], datetime] = utcnow):
        self.transport = transport
        self.clock = clock

    def verify(self, msisdn: str, center: LatLon, radius_m: float, max_age_s: int | None = None) -> VerificationResult:
        body: dict[str, Any] = {
            "device": {"phoneNumber": to_e164(msisdn)},
            "area": {"areaType": "CIRCLE",
                     "center": {"latitude": center.lat, "longitude": center.lon},
                     "radius": int(radius_m)},
        }
        if max_age_s is not None:
            body["maxAge"] = int(max_age_s)
        resp = self.transport.send(ApiRequest(API, "POST", PATH, body=body))
        return parse_verification_response(msisdn, resp.status, resp.body, self.transport.source)
