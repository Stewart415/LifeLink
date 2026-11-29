"""Normalised result types shared by every adapter, the simulator and the classifier.

Rules:
- Every result carries a ``source`` label so the UI can say exactly what was live,
  replayed from a captured sandbox response, mocked from the spec, or simulated.
- "Unknown" is a first-class value, never an exception. Stale, missing or
  unsupported data produces an explicit unknown with a reason.
- All datetimes are timezone-aware UTC. Convert to local time only for display.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum


class Source(str, Enum):
    SANDBOX_LIVE = "sandbox-live"          # real call to the TDev sandbox
    SANDBOX_FIXTURE = "sandbox-fixture"    # replay of a captured sandbox response
    MOCK_PER_SPEC = "mock-per-spec"        # shape built from public spec, never seen live
    SIMULATED = "simulated"                # produced by our simulator
    MOCK_SERVER = "mock-server"            # real HTTP calls to our local mock server (lifeline/mockserver.py)


# --------------------------------------------------------------------------- errors

class ErrorCategory(str, Enum):
    NO_LOCATION = "no_location"                # network has nothing to say about where the device is
    CONSTRAINT_NOT_MET = "constraint_not_met"  # maxAge / maxSurface could not be satisfied; retry looser
    NOT_ELIGIBLE = "not_eligible"              # device not eligible (e.g. not on Telstra, unsupported id)
    NOT_MONITORED = "not_monitored"            # unknown device or no permission to see it
    AREA_NOT_COVERED = "area_not_covered"      # network cannot answer for that area
    ALREADY_EXISTS = "already_exists"          # e.g. subscription already exists (harmless)
    CLIENT_BUG = "client_bug"                  # our request was wrong: system alert, NEVER a crew verdict
    AUTH = "auth"                              # token missing/expired/rejected: system alert, NEVER a crew verdict
    TRANSIENT = "transient"                    # 5xx / transport failure: retry later
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ApiError:
    api: str
    http_status: int | None
    code: str                 # normalised (prefix removed, upper case)
    raw_code: str | None      # exactly as the API sent it
    message: str
    category: ErrorCategory
    subject: str | None = None  # e.g. the MSISDN an item-level error refers to

    @property
    def is_client_bug(self) -> bool:
        return self.category in (ErrorCategory.CLIENT_BUG, ErrorCategory.AUTH)


# --------------------------------------------------------------- network availability

@dataclass(frozen=True)
class AreaQuery:
    suburb: str
    state: str
    postcode: str

    def matches(self, other: "AreaQuery") -> bool:
        return (self.suburb.strip().lower(), self.state.strip().upper(), self.postcode.strip()) == (
            other.suburb.strip().lower(), other.state.strip().upper(), other.postcode.strip())


class OutageStatus(str, Enum):
    NONE_LISTED = "none_listed"            # empty lists: NOT proof the network is healthy
    PLANNED_UPCOMING = "planned_upcoming"
    CURRENT_PLANNED = "current_planned"
    CURRENT_UNPLANNED = "current_unplanned"
    UNKNOWN = "unknown"                    # error or no data


@dataclass(frozen=True)
class Outage:
    area: AreaQuery
    start: datetime | None
    end: datetime | None
    duration_s: int | None
    root_cause: str | None
    description: str | None
    is_planned: bool | None
    technology: str | None   # one technology per record, e.g. "4G" or "5G"
    bucket: str              # past | current | near_future | far_future

    def active_at(self, t: datetime) -> bool:
        if self.start is None:
            return self.bucket == "current"
        if self.end is None:
            return self.start <= t
        return self.start <= t <= self.end


@dataclass
class AvailabilityResult:
    query: AreaQuery
    status: OutageStatus
    outages: list[Outage]
    as_of: datetime | None
    source: Source
    error: ApiError | None = None
    note: str | None = None

    def active_outages(self, t: datetime) -> list[Outage]:
        return [o for o in self.outages if o.active_at(t) or o.bucket == "current"]


# --------------------------------------------------------------- loss of connectivity

class ConnState(str, Enum):
    LOST = "lost"
    CONNECTED = "connected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Subscription:
    msisdn: str
    subscription_id: str
    callback_url: str | None
    item_status: int | None   # create response has it per item; list response does not
    source: Source


@dataclass
class SubscriptionBatch:
    subscriptions: list[Subscription]
    errors: list[ApiError]
    as_of: datetime | None
    source: Source
    limit: int | None = None

    @property
    def partial(self) -> bool:
        return bool(self.subscriptions) and bool(self.errors)


@dataclass(frozen=True)
class ConnectivityEvent:
    msisdn: str
    state: ConnState
    event_time: datetime
    reason: str | None
    source: Source


# ----------------------------------------------------------------------- location

@dataclass(frozen=True)
class LatLon:
    lat: float
    lon: float


@dataclass(frozen=True)
class LocationArea:
    area_type: str                       # "CIRCLE" | "POLYGON"
    center: LatLon | None = None         # circle centre
    radius_m: float | None = None        # circle radius
    boundary: tuple[LatLon, ...] = ()    # polygon vertices (not closed)

    @property
    def centroid(self) -> LatLon:
        from . import geo
        if self.area_type == "CIRCLE":
            assert self.center is not None
            return self.center
        return geo.polygon_centroid(self.boundary)

    @property
    def area_m2(self) -> float:
        from . import geo
        if self.area_type == "CIRCLE":
            return geo.circle_area_m2(self.radius_m or 0.0)
        return geo.polygon_area_m2(self.boundary)

    @property
    def worst_case_radius_m(self) -> float:
        """Largest distance from the centroid to the edge: a single uncertainty number for either shape."""
        from . import geo
        if self.area_type == "CIRCLE":
            return float(self.radius_m or 0.0)
        c = self.centroid
        return max(geo.haversine_m(c, p) for p in self.boundary)


@dataclass
class LocationResult:
    msisdn: str
    area: LocationArea | None
    last_location_time: datetime | None
    retrieved_at: datetime
    source: Source
    error: ApiError | None = None

    @property
    def available(self) -> bool:
        return self.area is not None and self.error is None

    @property
    def age_s(self) -> float | None:
        if self.last_location_time is None:
            return None
        return (self.retrieved_at - self.last_location_time).total_seconds()


class VerificationVerdict(str, Enum):
    TRUE = "TRUE"
    FALSE = "FALSE"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"   # in the CAMARA spec; no sandbox scenario returns it, but handle it


@dataclass
class VerificationResult:
    msisdn: str
    verdict: VerificationVerdict
    match_rate: int | None          # only present on PARTIAL
    last_location_time: datetime | None
    source: Source
    error: ApiError | None = None


# ------------------------------------------------------------- coverage layer (ours)

@dataclass(frozen=True)
class KnownGap:
    """A blackspot in OUR coverage layer (learned from simulated device logs).

    None of the four Telstra APIs provide coverage or signal strength, so this
    layer is always labelled simulated in the prototype.
    """
    gap_id: str
    center: LatLon
    radius_m: float
    expected_duration: timedelta
    source: Source = Source.SIMULATED
    learned_from: int = 0     # >0: learned from this many earlier crew silences (not from the coverage map)


@dataclass(frozen=True)
class GpsFix:
    """A device's own GPS position, carried in its heartbeat or in a duress alert (our telemetry)."""
    pos: LatLon
    at: datetime
    accuracy_m: float = 15.0      # typical outdoor GPS; poor indoors
    device: str = ""              # "mdt" | "phone"


@dataclass
class DuressSignal:
    pressed_at: datetime
    delivered_at: datetime
    device: str          # device it was pressed on: "phone" | "mdt" | "radio"
    path: str = "direct" # direct | queued | relay (to the vehicle MDT) | satellite (satellite text) | gwn_radio
    pressed_gps: GpsFix | None = None   # GPS recorded at the moment of the press (phone/MDT only)
