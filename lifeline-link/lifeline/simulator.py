"""Scenario simulator with ground truth.

The world answers API requests in the SAME raw shapes the sandbox returned, through
SimTransport, so the real adapter parsers are exercised. Everything it produces is labelled
``simulated``. Each incident has a known true cause, so the classifier can be scored.

Model (deliberately small):
- Each crew has an MDT (vehicle) and usually a phone, both on Telstra SIMs. The MDT may also
  have a backup carrier (other_bearer_up): heartbeats keep flowing while the Telstra SIM is lost.
- Devices send a heartbeat every 30 s while online. Heartbeats are our own telemetry.
- When a Telstra SIM drops, a Loss of Connectivity event is delivered after ``loc_latency``.
  No reconnect event (none seen in the spec); recovery is inferred from heartbeats.
- Crews are stationary during an incident (position + optional scene).
- Our coverage layer (``known_gaps``) may disagree with the truth (wrong duration, missing gaps).
- The radio is NOT modelled as a data feed; a dispatcher radio-check result can be scripted.
"""
from __future__ import annotations

import hashlib
import random
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import geo
from .adapters.availability import AvailabilityClient
from .adapters.base import ApiRequest, ApiResponse
from .adapters.connectivity import ConnectivityClient, parse_event
from .adapters.location_retrieval import LocationRetrievalClient
from .adapters.location_verification import LocationVerificationClient
from .classifier import Evidence
from .coverage import SilenceRecord, learn_gaps
from .models import AreaQuery, DuressSignal, GpsFix, KnownGap, LatLon, LocationArea, Source
from .phone import normalise, to_loc
from .timeutil import format_named_tz, parse_iso, to_epoch_ms, to_iso_z

UTC = timezone.utc
ORIGIN = datetime(2026, 11, 26, 2, 0, tzinfo=UTC)   # 12:00 Brisbane; heartbeat grid anchor
HB = timedelta(seconds=30)

PENRITH = AreaQuery("Penrith", "NSW", "2750")           # a sandbox-supported suburb
PENRITH_CENTRE = LatLon(-33.7507, 150.6877)


@dataclass
class Interval:
    start: datetime
    end: datetime | None = None   # None = open-ended

    def contains(self, t: datetime) -> bool:
        return self.start <= t and (self.end is None or t < self.end)


@dataclass
class Device:
    msisdn: str
    kind: str                                         # "mdt" | "phone"
    telstra_down: list[Interval] = field(default_factory=list)
    other_bearer_up: list[Interval] = field(default_factory=list)
    app_down: list[Interval] = field(default_factory=list)   # app/software frozen: SIM stays on the network

    def telstra_online(self, t: datetime) -> bool:
        return not any(i.contains(t) for i in self.telstra_down)

    def bearer_at(self, t: datetime) -> str | None:
        """Which network the SIM/modem is attached to (independent of whether the app is running)."""
        if self.telstra_online(t):
            return "telstra"
        if any(i.contains(t) for i in self.other_bearer_up):
            return "other"
        return None

    def reports_at(self, t: datetime) -> str | None:
        """Bearer the app can send on at t (None if no signal or the app is frozen)."""
        if any(i.contains(t) for i in self.app_down):
            return None
        return self.bearer_at(t)


@dataclass
class Crew:
    crew_id: str
    area: AreaQuery
    position: LatLon
    job_stage: str
    mdt: Device
    phone: Device | None = None
    scene: LatLon | None = None
    job_type: str = "general"
    single_officer: bool = False
    moves: list[tuple[datetime, LatLon]] = field(default_factory=list)   # vehicle waypoints after ``position``
    phone_moves: list[tuple[datetime, LatLon]] | None = None   # crew phone's own path; None = stays with the vehicle
    arrived_at: datetime | None = None                         # when the crew marked on scene

    def device_pos(self, kind: str, t: datetime) -> LatLon:
        return self.position_at(t, self.phone_moves) if kind == "phone" and self.phone_moves is not None \
            else self.position_at(t)

    def position_at(self, t: datetime, moves=None) -> LatLon:
        """Piecewise-linear movement through ``moves``; stationary if there are none."""
        moves = self.moves if moves is None else moves
        if not moves or t <= moves[0][0]:
            return self.position if not moves or t < moves[0][0] else moves[0][1]
        pts = moves
        for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
            if t0 <= t <= t1:
                f = (t - t0) / (t1 - t0)
                return LatLon(p0.lat + (p1.lat - p0.lat) * f, p0.lon + (p1.lon - p0.lon) * f)
        return pts[-1][1]

    def devices(self) -> list[Device]:
        return [d for d in (self.mdt, self.phone) if d is not None]


@dataclass
class SimOutage:
    area: AreaQuery
    start: datetime
    end: datetime
    is_planned: bool
    technology: str
    listed_at: datetime


@dataclass
class DuressPress:
    at: datetime
    device: str = "phone"     # crews carry the phone, so that's where duress is usually pressed
    radio: bool = False       # crew also pressed the emergency button on their GWN radio


GWN_DELAY = timedelta(seconds=10)   # assumed: radio emergency reaches the radio dispatch system almost at once


# Assumed satellite text delivery delay (direct-to-cell texting is slower than mobile data and
# needs a clear view of the sky). Real latency varies; treat as a modelling assumption.
SAT_DELAY = timedelta(minutes=3)


@dataclass
class World:
    crews: dict[str, Crew]
    outages: list[SimOutage] = field(default_factory=list)
    known_gaps: list[KnownGap] = field(default_factory=list)
    acks: dict[str, datetime] = field(default_factory=dict)
    duress: dict[str, DuressPress] = field(default_factory=dict)
    radio: dict[str, list[tuple[datetime, str]]] = field(default_factory=dict)
    called_in: dict[str, datetime] = field(default_factory=dict)  # crew phoned in "we're OK" at this time
    called_in_hold: timedelta = timedelta(minutes=30)

    def called_in_at(self, crew_id: str, t: datetime) -> bool:
        c = self.called_in.get(crew_id)
        return c is not None and c <= t < c + self.called_in_hold
    location_unavailable: set[str] = field(default_factory=set)
    loc_latency: timedelta = timedelta(seconds=60)
    callback_url: str = "https://lifeline.example/loc-callback"
    # duress delivery improvements (switchable for before/after comparison)
    sat_delay: timedelta = SAT_DELAY
    relay_enabled: bool = True                                   # phone hands duress to the vehicle MDT
    satellite_enabled: bool = True                               # phone sends duress as a satellite text
    sky: dict[str, str] = field(default_factory=dict)            # crew -> "open" | "covered" | "none" (no satellite-capable phone)
    phone_near_mdt: dict[str, bool] = field(default_factory=dict)  # within Bluetooth/Wi-Fi range of the vehicle
    gap_exit: dict[str, datetime] = field(default_factory=dict)  # system's estimate of when the crew leaves the gap (route + speed)
    gwn_ok: dict[str, bool] = field(default_factory=dict)        # GWN radio coverage where the crew is (default yes)
    indoors: set[str] = field(default_factory=set)               # crews inside a building (GPS degraded)
    history: list[SilenceRecord] = field(default_factory=list)   # earlier crew silences (for learned gaps)
    fade: dict[str, datetime] = field(default_factory=dict)      # crew -> time signal hits nothing after fading (MDT log)

    def signal_dbm(self, crew_id: str, t: datetime) -> float:
        """Signal strength logged by the crew phone app in each report (simulated). Normal is about -85 dBm;
        before a blackspot it fades over 2 minutes to about -118 dBm."""
        base = -85.0 + (zlib.crc32(f"{crew_id}{int(t.timestamp()) // 30}".encode()) % 7) - 3   # deterministic jitter
        end = self.fade.get(crew_id)
        start = end - timedelta(minutes=2, seconds=30) if end is not None else None
        if end is not None and start <= t < end:
            f = min(1.0, (t - start) / timedelta(minutes=2))     # bottoms out at the last report before the drop
            return base + (-118.0 - base) * f
        return base

    # ----------------------------------------------------------------- lookups
    def device(self, msisdn: str) -> tuple[Crew, Device] | None:
        m = normalise(msisdn)
        for c in self.crews.values():
            for d in c.devices():
                if d.msisdn == m:
                    return c, d
        return None

    @staticmethod
    def _grid_floor(t: datetime) -> datetime:
        steps = int((t - ORIGIN) // HB)
        return ORIGIN + steps * HB

    def last_heartbeat(self, d: Device, t: datetime, bearer: str | None = None,
                       sim: bool = False) -> tuple[datetime, str] | None:
        """Last 30-s tick the app reported (``sim=True``: last tick the SIM was attached)."""
        hb = self._grid_floor(t)
        for _ in range(int(timedelta(hours=6) / HB)):
            b = d.bearer_at(hb) if sim else d.reports_at(hb)
            if b is not None and (bearer is None or b == bearer):
                return hb, b
            hb -= HB
        return None

    def first_online(self, d: Device, t: datetime, limit: datetime) -> datetime | None:
        hb = self._grid_floor(t)
        if hb < t:
            hb += HB
        while hb <= limit:
            if d.reports_at(hb) is not None:
                return hb
            hb += HB
        return None

    def gps_accuracy(self, crew_id: str, device: str = "phone") -> float:
        """Phone GPS is poor inside buildings; the vehicle MDT stays outside."""
        return 50.0 if (crew_id in self.indoors and device == "phone") else 15.0

    def loc_events_delivered(self, t: datetime) -> list[dict[str, Any]]:
        """Raw callback payloads Telstra would have pushed by time t (assumed flat shape)."""
        out = []
        for c in self.crews.values():
            for d in c.devices():
                for i in d.telstra_down:
                    if i.start + self.loc_latency <= t:
                        out.append({"msisdn": to_loc(d.msisdn), "eventTime": to_iso_z(i.start),
                                    "reason": "LOSS_OF_CONNECTIVITY"})
        return out

    def duress_delivered(self, crew_id: str, t: datetime, direct_only: bool = False) -> DuressSignal | None:
        """When (and how) a duress press reaches dispatch by time t.

        Existing paths (all the existing check-in system gets: ``direct_only=True``):
        - direct/queued: from the device it was pressed on, as soon as that device has signal
        - gwn_radio: the crew's radio emergency button, if pressed and there is GWN coverage
        Lifeline Link additions:
        - relay: the phone hands it to the vehicle MDT over Bluetooth/Wi-Fi, if in range and the MDT has signal
        - satellite: the phone sends a satellite text, if the sky is open (SAT_DELAY later)
        """
        p = self.duress.get(crew_id)
        if p is None or p.at > t:
            return None
        crew = self.crews[crew_id]
        src = crew.phone if (p.device == "phone" and crew.phone) else crew.mdt
        options: list[tuple[datetime, str]] = []
        own = self.first_online(src, p.at, t)
        if own is not None:
            options.append((own, "direct" if own - p.at <= timedelta(seconds=60) else "queued"))
        if p.radio and self.gwn_ok.get(crew_id, True) and p.at + GWN_DELAY <= t:
            options.append((p.at + GWN_DELAY, "gwn_radio"))
        if not direct_only:
            other = crew.mdt if src is not crew.mdt else None
            if self.relay_enabled and other is not None and self.phone_near_mdt.get(crew_id, False):
                via = self.first_online(other, p.at, t)
                if via is not None:
                    options.append((via, "relay"))
            if self.satellite_enabled and src.kind == "phone" and self.sky.get(crew_id) == "open" \
                    and p.at + self.sat_delay <= t:
                options.append((p.at + self.sat_delay, "satellite"))
        if not options:
            return None
        when, path = min(options)
        gps = None if path == "gwn_radio" else GpsFix(crew.position_at(p.at), p.at,
                                                     self.gps_accuracy(crew_id, src.kind), src.kind)
        return DuressSignal(p.at, when, "radio" if path == "gwn_radio" else src.kind, path, gps)

    def radio_at(self, crew_id: str, t: datetime) -> str | None:
        res = None
        for when, result in sorted(self.radio.get(crew_id, [])):
            if when <= t:
                res = result
        return res

    # ------------------------------------------------------- API emulation
    def handle(self, req: ApiRequest, now: datetime) -> ApiResponse:
        if req.api == "network_availability":
            return self._availability(req, now)
        if req.api == "location_retrieval":
            return self._retrieval(req, now)
        if req.api == "location_verification":
            return self._verification(req, now)
        if req.api == "loss_of_connectivity":
            return self._loc(req, now)
        return ApiResponse(404, {"code": "NOT_FOUND", "message": req.api})

    def _availability(self, req: ApiRequest, now: datetime) -> ApiResponse:
        p = req.params or {}
        q = AreaQuery(p.get("suburb", ""), p.get("state", ""), p.get("postcode", ""))
        body: dict[str, Any] = {"correlation-id": str(uuid.uuid4()), "status": 200, "timestamp": to_epoch_ms(now),
                                "past": [], "near_future": [], "far_future": [], "current": []}
        for o in self.outages:
            if not o.area.matches(q) or o.listed_at > now:
                continue
            rec = {"state": o.area.state, "suburb": o.area.suburb, "postcode": o.area.postcode,
                   "start_timestamp": format_named_tz(o.start), "end_timestamp": format_named_tz(o.end),
                   "root_cause": "Planned Maintenance" if o.is_planned else "Unplanned outage",   # unplanned wording assumed
                   "duration": int((o.end - o.start).total_seconds()),
                   "description": "Customers may experience difficulties making and receiving calls or using data.",
                   "is_planned": o.is_planned, "technology": o.technology}
            if o.end < now:
                body["past"].append(rec)
            elif o.start <= now:
                body["current"].append(rec)
            elif o.start - now <= timedelta(days=7):
                body["near_future"].append(rec)
            else:
                body["far_future"].append(rec)
        return ApiResponse(200, body)

    def _err(self, status: int, code: str, msg: str) -> ApiResponse:
        return ApiResponse(status, {"message": msg, "status": status, "code": code,
                                    "sandbox": "Simulated by Lifeline Link."})

    def _network_area(self, msisdn: str, now: datetime) -> tuple[LocationArea, datetime] | ApiResponse:
        hit = self.device(msisdn)
        if hit is None:
            return self._err(404, "IDENTIFIER_NOT_FOUND", "The phone number provided is not associated with a customer account")
        crew, dev = hit
        if dev.msisdn in self.location_unavailable:
            return self._err(422, "LOCATION_RETRIEVAL.UNABLE_TO_LOCATE", "The network is unable to locate the device")
        radius = 300 + int(hashlib.md5(dev.msisdn.encode()).hexdigest(), 16) % 600   # 300–900 m, stable per device
        if dev.telstra_online(now):
            when = now
        else:
            last = self.last_heartbeat(dev, now, bearer="telstra", sim=True)
            if last is None:
                return self._err(422, "LOCATION_RETRIEVAL.UNABLE_TO_LOCATE", "The network is unable to locate the device")
            when = last[0]
        return LocationArea("CIRCLE", center=crew.device_pos(dev.kind, when), radius_m=float(radius)), when

    def _retrieval(self, req: ApiRequest, now: datetime) -> ApiResponse:
        body = req.body or {}
        res = self._network_area(body.get("device", {}).get("phoneNumber", ""), now)
        if isinstance(res, ApiResponse):
            return res
        area, when = res
        max_surface = body.get("maxSurface")
        if max_surface is not None and area.area_m2 > max_surface:
            return self._err(422, "LOCATION_RETRIEVAL.UNABLE_TO_FULFILL_MAX_SURFACE",
                             "Unable to provide accurate acceptable surface for location")
        max_age = body.get("maxAge")
        if max_age is not None and (now - when).total_seconds() > max_age:
            return self._err(422, "LOCATION_RETRIEVAL.UNABLE_TO_FULFILL_MAX_AGE", "Unable to provide expected freshness for location")
        return ApiResponse(200, {"lastLocationTime": to_iso_z(when),
                                 "area": {"areaType": "CIRCLE",
                                          "center": {"latitude": area.center.lat, "longitude": area.center.lon},
                                          "radius": int(area.radius_m)},
                                 "sandbox": "Simulated by Lifeline Link."})

    def _verification(self, req: ApiRequest, now: datetime) -> ApiResponse:
        body = req.body or {}
        target = body.get("area") or {}
        radius = float(target.get("radius", 0))
        if radius < 200:   # minimum area size is unknown for the real API; 200 m assumed here
            return self._err(422, "LOCATION_VERIFICATION.INVALID_AREA", "The requested area is too small")
        res = self._network_area(body.get("device", {}).get("phoneNumber", ""), now)
        if isinstance(res, ApiResponse):
            b = dict(res.body)
            b["code"] = str(b["code"]).replace("LOCATION_RETRIEVAL", "LOCATION_VERIFICATION")
            return ApiResponse(res.status, b)
        area, when = res
        c = target["center"]
        frac = geo.overlap_fraction(area, LatLon(c["latitude"], c["longitude"]), radius)
        out: dict[str, Any] = {"lastLocationTime": to_iso_z(when), "sandbox": "Simulated by Lifeline Link."}
        if frac >= 0.99:
            out["verificationResult"] = "TRUE"
        elif frac <= 0.01:
            out["verificationResult"] = "FALSE"
        else:
            out["verificationResult"] = "PARTIAL"
            out["matchRate"] = int(round(frac * 100))
        return ApiResponse(200, out)

    def _loc(self, req: ApiRequest, now: datetime) -> ApiResponse:
        subs = [{"subscriptionId": f"sim-{d.msisdn}", "msisdn": to_loc(d.msisdn),
                 "notificationDestination": self.callback_url}
                for c in self.crews.values() for d in c.devices()]
        if req.method == "POST":
            return ApiResponse(201, {"status": 201, "timeStamp": to_epoch_ms(now), "message": "successful",
                                     "subscriptions": [dict(s, status=201) for s in subs]})
        return ApiResponse(200, {"status": 200, "timeStamp": to_epoch_ms(now), "subscriptions": subs, "limit": 100})


class SimTransport:
    source = Source.SIMULATED

    def __init__(self, world: World, clock: Callable[[], datetime]):
        self.world = world
        self.clock = clock

    def send(self, req: ApiRequest) -> ApiResponse:
        return self.world.handle(req, self.clock())


# ------------------------------------------------------------- evidence collection

@dataclass
class Toggles:
    """Switch each Telstra API off for ablation runs."""
    availability: bool = True
    loss_of_connectivity: bool = True
    location_retrieval: bool = True
    location_verification: bool = True

    @classmethod
    def without(cls, api: str) -> "Toggles":
        t = cls()
        setattr(t, api, False)
        return t


SCENE_RADIUS_M = 600


class EvidenceCollector:
    """Calls the four adapters (via SimTransport) plus our own telemetry to build Evidence."""

    def __init__(self, world: World, toggles: Toggles | None = None, learn: bool = True, transport=None):
        """``transport`` defaults to answering in-process; pass a LiveTransport pointed at the mock
        server (serving this same world) to make every API call over real HTTP."""
        self.world = world
        self.toggles = toggles or Toggles()
        self.learned = learn_gaps(world.history) if learn else []
        self.fixes: dict[str, list[tuple[datetime, LatLon]]] = {}
        self.now = ORIGIN
        clock = lambda: self.now
        transport = transport or SimTransport(world, clock)
        self.availability = AvailabilityClient(transport, clock)
        self.retrieval = LocationRetrievalClient(transport, clock)
        self.verification = LocationVerificationClient(transport, clock)
        self.connectivity = ConnectivityClient(transport, clock)
        self._avail_cache: dict[tuple, Any] = {}
        if self.toggles.loss_of_connectivity:
            self.subscriptions = self.connectivity.subscribe(
                [d.msisdn for c in world.crews.values() for d in c.devices()], world.callback_url)

    def _lost_at(self, d: Device, events: dict[str, list[datetime]]) -> datetime | None:
        """Telstra SIM currently lost per LoC: latest event newer than the last Telstra heartbeat."""
        times = [t for t in events.get(d.msisdn, []) if t <= self.now]
        if not times:
            return None
        latest = max(times)
        last_tel = self.world.last_heartbeat(d, self.now, bearer="telstra", sim=True)
        if last_tel is None or latest > last_tel[0]:
            return latest
        return None

    def collect(self, crew_id: str, now: datetime) -> Evidence:
        self.now = now
        w, tg = self.world, self.toggles
        crew = w.crews[crew_id]
        mdt_hb = w.last_heartbeat(crew.mdt, now)
        phone_hb = w.last_heartbeat(crew.phone, now) if crew.phone else None
        ev = Evidence(
            crew_id=crew_id, now=now, job_stage=crew.job_stage, job_type=crew.job_type,
            mdt_last_hb=mdt_hb[0] if mdt_hb else None, mdt_last_bearer=mdt_hb[1] if mdt_hb else None,
            has_phone=crew.phone is not None, phone_last_hb=phone_hb[0] if phone_hb else None,
            loc_enabled=tg.loss_of_connectivity,
        )
        # Loss of Connectivity: parse pushed events with the real adapter parser.
        if tg.loss_of_connectivity:
            events: dict[str, list[datetime]] = {}
            for payload in w.loc_events_delivered(now):
                e = parse_event(payload, Source.SIMULATED)
                events.setdefault(e.msisdn, []).append(e.event_time)
            ev.mdt_telstra_lost_at = self._lost_at(crew.mdt, events)
            if crew.phone:
                ev.phone_telstra_lost_at = self._lost_at(crew.phone, events)
            # Peers: other crews in the same suburb whose Telstra SIMs are still lost and dropped
            # within 10 min of this crew. Counts stay valid for as long as the outage lasts.
            own = [t for t in (ev.mdt_telstra_lost_at, ev.phone_telstra_lost_at) if t]
            ref = min(own) if own else None
            peers = 0
            if ref is not None:
                for other in w.crews.values():
                    if other.crew_id == crew_id or not other.area.matches(crew.area):
                        continue
                    lost = [self._lost_at(d, events) for d in other.devices()]
                    if any(t is not None and abs((t - ref).total_seconds()) <= 600 for t in lost):
                        peers += 1
            ev.peer_losses = peers
        # Network Availability (cached per area per tick).
        if tg.availability:
            key = (crew.area, now)
            if key not in self._avail_cache:
                self._avail_cache[key] = self.availability.status(crew.area)
            ev.availability = self._avail_cache[key]
        # Location Retrieval: crew phone if present, else MDT.
        target = crew.phone or crew.mdt
        if tg.location_retrieval:
            ev.location = self.retrieval.retrieve(target.msisdn)
        # Location Verification: only meaningful when there is a scene to check against.
        if tg.location_verification and crew.job_stage == "on_scene" and crew.scene is not None:
            ev.verification = self.verification.verify(target.msisdn, crew.scene, SCENE_RADIUS_M)
        # Crew phone app signal log (ours): strength in its last report and the fall over the 2 minutes
        # before it. The MDT does not log signal strength, so MDT-only crews have no signal log.
        if phone_hb:
            last_sig = w.signal_dbm(crew_id, phone_hb[0])
            ev.signal_last_dbm = last_sig
            ev.signal_drop_db = w.signal_dbm(crew_id, phone_hb[0] - timedelta(minutes=2)) - last_sig
        # Movement seen by the network: compare fresh network fixes over time.
        if ev.location is not None and ev.location.available and ev.location.age_s is not None \
                and ev.location.age_s <= 120:
            hist = self.fixes.setdefault(crew_id, [])
            c = ev.location.area.centroid
            if not hist or hist[-1][0] < now:
                hist.append((now, c))
            # Moving = the fix is 300 m or more from where it was 2 minutes earlier.
            moved_at = None
            for t, p in hist:
                earlier = [q for tq, q in hist if timedelta(minutes=2) <= t - tq <= timedelta(minutes=3)]
                if earlier and geo.haversine_m(p, earlier[-1]) >= 300:
                    moved_at = t
            ev.net_last_moved = moved_at
        # Device GPS travels in each heartbeat: the most recent report from any crew device.
        hbs = [(h[0], kind) for h, kind in ((mdt_hb, "mdt"), (phone_hb, "phone")) if h]
        if hbs:
            last, kind = max(hbs)
            ev.last_gps = GpsFix(crew.device_pos(kind, last), last, w.gps_accuracy(crew_id, kind), kind)
        # Scene geofence inputs: each device's own GPS, and vehicle speed from its last two fixes.
        ev.scene, ev.arrived_at = crew.scene, crew.arrived_at
        if mdt_hb:
            t1 = mdt_hb[0]
            ev.mdt_gps = GpsFix(crew.position_at(t1), t1, 15.0, "mdt")
            ev.vehicle_speed_kmh = geo.haversine_m(crew.position_at(t1), crew.position_at(t1 - timedelta(seconds=60))) * 0.06
        if phone_hb:
            ev.phone_gps = GpsFix(crew.device_pos("phone", phone_hb[0]), phone_hb[0],
                                  w.gps_accuracy(crew_id, "phone"), "phone")
        # Our coverage layer (simulated): look up the gap at the last GPS position.
        pos = ev.last_gps.pos if ev.last_gps else crew.position
        for g in w.known_gaps:
            if geo.haversine_m(pos, g.center) <= g.radius_m:
                ev.known_gap = g
                ev.gap_exit_eta = w.gap_exit.get(crew_id)
                break
        else:
            for g in self.learned:
                if geo.haversine_m(pos, g.center) <= g.radius_m:
                    ev.known_gap = g
                    break
        # Our own outage signal: other crews in the suburb whose reports stopped within 2 min of this crew's.
        own_last = max([h[0] for h in (mdt_hb, phone_hb) if h] or [now])
        if (now - own_last).total_seconds() > 90:
            n = 0
            for other in w.crews.values():
                if other.crew_id == crew_id or not other.area.matches(crew.area):
                    continue
                last = [w.last_heartbeat(d, now) for d in other.devices()]
                last_t = max([x[0] for x in last if x] or [now])
                if (now - last_t).total_seconds() > 90 and abs((last_t - own_last).total_seconds()) <= 120:
                    n += 1
            ev.hb_peers = n
        ack = w.acks.get(crew_id)
        ev.gap_acknowledged = ack is not None and ack <= now
        ev.duress = w.duress_delivered(crew_id, now)
        ev.radio = w.radio_at(crew_id, now)
        ev.called_in = w.called_in_at(crew_id, now)
        ev.single_officer = crew.single_officer
        return ev


class SimToolbox:
    """The agent's read-only tools for one crew, backed by the same adapters the collector uses."""

    def __init__(self, collector: EvidenceCollector, crew_id: str):
        self.c, self.crew = collector, collector.world.crews[crew_id]

    def _target(self) -> Device:
        return self.crew.phone or self.crew.mdt

    def retrieve_location(self, max_surface_m2: int | None = None):
        if not self.c.toggles.location_retrieval:
            return None
        return self.c.retrieval.retrieve(self._target().msisdn, max_surface_m2=max_surface_m2)

    def verify_scene(self):
        if not self.c.toggles.location_verification or self.crew.scene is None:
            return None
        return self.c.verification.verify(self._target().msisdn, self.crew.scene, SCENE_RADIUS_M)

    def outage(self):
        if not self.c.toggles.availability:
            return None
        return self.c.availability.status(self.crew.area)

    def nearest_units(self) -> list[tuple[str, float]]:
        w, now, out = self.c.world, self.c.now, []
        for other in w.crews.values():
            if other.crew_id == self.crew.crew_id:
                continue
            hb = w.last_heartbeat(other.mdt, now)
            if hb and (now - hb[0]).total_seconds() <= 90:
                out.append((other.crew_id, geo.haversine_m(self.crew.position, other.position)))
        return sorted(out, key=lambda x: x[1])


# ------------------------------------------------------------------ incidents

TRUTHS = ("DEAD_ZONE", "INDOOR", "NETWORK_OUTAGE", "DEVICE_FAULT", "CARRIER_FAILOVER", "INCIDENT",
          "DURESS_IN_GAP", "DURESS_INDOOR", "APP_FAULT")
SHOULD_ESCALATE = {"INCIDENT", "DURESS_IN_GAP", "DURESS_INDOOR"}
SKY_TEXT = {"open": "Open sky, so the phone can send a satellite text.",
            "covered": "Under tree cover, so a satellite text can't get out.",
            "none": "The crew phone can't send satellite texts."}


@dataclass
class Incident:
    name: str
    truth: str
    world: World
    focal: str
    silence_start: datetime
    window_end: datetime
    duress_pressed_at: datetime | None = None
    description: str = ""


_seq = [61412340001]


def _msisdn() -> str:
    n = _seq[0]
    _seq[0] += 1
    return str(n)   # avoids every sandbox trigger number


def _crew(cid: str, pos: LatLon, stage: str = "en_route", phone: bool = True, job: str = "general") -> Crew:
    return Crew(cid, PENRITH, pos, stage, Device(_msisdn(), "mdt"), Device(_msisdn(), "phone") if phone else None,
                job_type=job)


def _add_priors(w: World, pos: LatLon, n: int, dur: timedelta, s: datetime) -> None:
    """Earlier crew silences near ``pos`` that each ended safely (crew reported again nearby)."""
    for i in range(n):
        start = s - timedelta(days=i + 1, hours=3)
        w.history.append(SilenceRecord(geo.offset(pos, 150 * (i - 1), 100 * i), start, start + dur * (0.9 + 0.1 * i),
                                       geo.offset(pos, 1200, 200)))


JOB_TYPICAL_MIN = {"fall": 20, "chest_pain": 25, "cardiac_arrest": 40, "general": 20}   # assumed


def make_incident(truth: str, p: dict[str, Any] | None = None, name: str | None = None) -> Incident:
    """Build one incident. ``p`` holds the parameters; missing ones take sensible defaults."""
    p = dict(p or {})
    s = ORIGIN + timedelta(minutes=10)
    m = lambda x: timedelta(minutes=x)
    pos = geo.offset(PENRITH_CENTRE, p.get("east_m", 800), p.get("north_m", -400))
    focal = _crew("AMB-14", pos, p.get("stage", "en_route"), job=p.get("job", "fall"))
    crews = {focal.crew_id: focal}
    for i, (e, n) in enumerate([(-1500, 900), (2200, 1200)]):           # healthy background crews
        b = _crew(f"AMB-{30 + i}", geo.offset(PENRITH_CENTRE, e, n))
        crews[b.crew_id] = b
    w = World(crews)
    end_dur = p.get("duration_min", 12)
    pressed = None
    desc = ""

    def all_down(c: Crew, start, stop):
        for d in c.devices():
            d.telstra_down.append(Interval(start, stop))

    if truth in ("DEAD_ZONE", "DURESS_IN_GAP"):
        true_d = m(end_dur)
        all_down(focal, s, s + true_d)
        if not p.get("gap_known", True) and p.get("priors", 0):
            _add_priors(w, pos, p["priors"], m(end_dur), s)
        if p.get("fade", True):
            w.fade[focal.crew_id] = s
        if p.get("gap_known", True):
            w.known_gaps.append(KnownGap("GAP-PEN-07", pos, 1500, m(p.get("expected_min", end_dur))))
            if p.get("route_known", True):
                # The pre-gap warning works out when the crew should come out the other side from the
                # route and current speed. Traffic and stops make that estimate wrong by exit_error_min.
                w.gap_exit[focal.crew_id] = s + true_d + m(p.get("exit_error_min", 0))
        if p.get("acked", True):
            w.acks[focal.crew_id] = s - m(8)
        desc = f"Crew drives into a {end_dur}-min blackspot."
        if not p.get("gap_known", True):
            k = p.get("priors", 0)
            desc += (" It isn't on the coverage map." + (f" {k} earlier crew silence{'s' if k != 1 else ''} here "
                     f"{'were' if k != 1 else 'was'} recorded" if k else " No crew has been silent here before")
                     + (", enough to learn it as a gap." if k >= 2 else ", not enough to learn it as a gap." if k else "."))
        if p.get("gap_known", True) and not p.get("route_known", True):
            desc += " No route on file, so the deadline falls back to the gap's typical length."
        if truth == "DURESS_IN_GAP":
            sky = p.get("sky", "none")
            w.sky[focal.crew_id] = sky
            pressed = s + m(p.get("press_after_min", 3))
            w.duress[focal.crew_id] = DuressPress(pressed, "phone", p.get("radio_duress", False))
            w.gwn_ok[focal.crew_id] = p.get("gwn_ok", True)
            desc += f" Duress pressed on the phone {p.get('press_after_min', 3)} min in. {SKY_TEXT[sky]}"
            if p.get("radio_duress"):
                desc += (" The crew also pressed the radio emergency button, which gets out over GWN." if p.get("gwn_ok", True)
                         else " The crew also pressed the radio emergency button, but there is no GWN coverage here.")
    elif truth in ("INDOOR", "DURESS_INDOOR"):
        focal.job_stage = "on_scene"
        focal.scene = geo.offset(pos, 40, 30)
        focal.phone.telstra_down.append(Interval(s, s + m(end_dur)))
        w.phone_near_mdt[focal.crew_id] = p.get("near_mdt", True)
        w.indoors.add(focal.crew_id)
        desc = (f"{focal.job_type.replace('_', ' ').capitalize()} job: crew inside a building on scene; phone has no "
                f"signal for {end_dur} min, MDT at the kerb is fine.")
        if truth == "DURESS_INDOOR":
            pressed = s + m(p.get("press_after_min", 3))
            w.duress[focal.crew_id] = DuressPress(pressed, "phone", p.get("radio_duress", False))
            w.gwn_ok[focal.crew_id] = p.get("gwn_ok", True)
            w.sky[focal.crew_id] = "covered"   # indoors: no satellite
            desc += (f" Duress pressed on the phone {p.get('press_after_min', 3)} min in"
                     + (". The walls are thin enough for a Bluetooth/Wi-Fi link to the vehicle MDT parked outside. "
                        "In a thick concrete building that link would fail, and the crew's GWN radio emergency "
                        "button remains the main way to raise duress."
                        if p.get("near_mdt", True) else
                        ". Thick concrete walls block the Bluetooth/Wi-Fi link to the vehicle MDT."))
            if p.get("radio_duress"):
                desc += (" The crew also pressed the radio emergency button, and the GWN radio signal gets out of the building."
                         if p.get("gwn_ok", True) else
                         " The crew also pressed the radio emergency button, but GWN radio can't get out of the basement either.")
            elif not p.get("near_mdt", True):
                desc += " The alert waits for the phone's own signal."
    elif truth == "NETWORK_OUTAGE":
        dur = m(end_dur)
        all_down(focal, s, s + dur)
        for i in range(p.get("n_peers", 3)):
            c = _crew(f"AMB-{40 + i}", geo.offset(PENRITH_CENTRE, -600 + 500 * i, 300))
            crews[c.crew_id] = c
            all_down(c, s, s + dur)
        planned = p.get("planned", False)
        listed = s - timedelta(days=2) if planned else s + m(p.get("lag_min", 0))
        for tech in p.get("techs", ("4G", "5G")):          # an outage that drops every crew covers both layers
            w.outages.append(SimOutage(PENRITH, s, s + dur, planned, tech, listed))
        desc = (f"Area outage: {p.get('n_peers', 3) + 1} crews drop together for {end_dur} min; "
                f"listed {'in advance (planned)' if planned else str(p.get('lag_min', 0)) + ' min after it starts'}.")
    elif truth == "DEVICE_FAULT":
        focal.mdt.telstra_down.append(Interval(s, s + m(end_dur)))
        desc = "Vehicle MDT fails; crew phone keeps working."
    elif truth == "CARRIER_FAILOVER":
        focal.mdt.telstra_down.append(Interval(s, s + m(end_dur)))
        focal.mdt.other_bearer_up.append(Interval(s, s + m(end_dur)))
        desc = "MDT's Telstra SIM drops; it keeps reporting via its backup carrier."
    elif truth == "GEOFENCE":
        # Devices keep reporting; something leaves the scene geofence with no status update.
        kind = p.get("kind", "vehicle_taken")
        focal.job_stage, focal.scene = "on_scene", geo.offset(pos, 40, 30)
        focal.arrived_at = s - m(p.get("arrived_min", 20))
        end_dur = 10
        away = lambda kmh, mins: [(s, pos), (s + m(mins), geo.offset(pos, -kmh * 1000 / 60 * mins * 0.8, -kmh * 1000 / 60 * mins * 0.6))]
        if kind == "vehicle_taken":
            focal.moves, focal.phone_moves = away(60, 6), [(s, pos)]
            desc = "Crew is on scene. The vehicle drives away at 60 km/h while the crew phone stays at the scene."
        elif kind == "flee":
            focal.moves = away(80, 6)
            desc = (f"Crew arrived on scene {p.get('arrived_min', 20)} min ago. The vehicle and crew suddenly leave "
                    f"at 80 km/h with no status update.")
        elif kind == "no_status":
            focal.moves = away(40, 8)
            desc = "After 25 min on scene the crew leaves for hospital at 40 km/h but forgets to update their status."
        else:   # wander
            focal.phone_moves = [(s, pos), (s + m(6), geo.offset(pos, 420, -330))]
            desc = "Crew is on scene. The officer's phone moves 530 m away from the scene while the vehicle stays."
    elif truth == "APP_FAULT":
        focal.phone = None                               # MDT-only crew
        focal.job_stage = "transporting"
        focal.mdt.app_down.append(Interval(s, s + m(end_dur)))
        if p.get("moving", True):
            dest = geo.offset(pos, p.get("move_east_m", -3000), p.get("move_north_m", 1500))
            focal.moves = [(s, pos), (s + m(p.get("drive_min", 15)), dest)]
        desc = (f"The MDT's software freezes for {end_dur} min while the crew "
                + ("keeps driving to hospital" if p.get("moving", True) else "waits at hospital")
                + ". Its SIM stays on the Telstra network. No crew phone.")
    elif truth == "INCIDENT":
        all_down(focal, s, None)
        end_dur = 30
        desc = "All crew devices drop at once in strong coverage with no outage (e.g. a crash damages equipment)."
        if p.get("weak_signal"):
            w.fade[focal.crew_id] = s
            desc += " It happens where the signal was already weak, so the phone's signal log looks like a blackspot."
        if p.get("in_learned_gap"):
            _add_priors(w, pos, 2, m(10), s)
            desc = ("All crew devices drop at once (e.g. a crash) at a spot where 2 earlier crews went quiet safely, "
                    "so it has been learned as a gap.")
    else:
        raise ValueError(truth)

    if p.get("partial_outage"):
        # Unrelated 5G-only outage listed in the suburb: devices fall back to 4G and keep working.
        w.outages.append(SimOutage(PENRITH, s - m(20), s + m(90), p.get("partial_planned", True), "5G", s - m(20)))
        desc = desc.replace(" in strong coverage with no outage", " in strong coverage")
        desc += " A 5G-only outage is listed in the suburb at the same time; devices fall back to 4G."
    if p.get("stale_location"):
        for d in focal.devices():
            w.location_unavailable.add(d.msisdn)
        desc += " Network location unavailable."
    if p.get("single_officer"):
        focal.single_officer = True
        desc += " Single-officer crew."
    if p.get("called_in_min") is not None:
        w.called_in[focal.crew_id] = s + m(p["called_in_min"])
        desc += f" The crew phones in at +{p['called_in_min']} min to say they're OK."
    for when_min, result in p.get("radio", []):
        w.radio.setdefault(focal.crew_id, []).append((s + m(when_min), result))

    window_end = s + max(m(end_dur) + m(15), m(45))
    return Incident(name or truth.lower(), truth, w, focal.crew_id, s, window_end, pressed, desc)


# Named demo scenarios (deterministic).
SCENARIOS: dict[str, tuple[str, dict[str, Any]]] = {
    "known_blackspot": ("DEAD_ZONE", {"duration_min": 12, "expected_min": 12, "acked": True}),
    "unexplained_silence": ("INCIDENT", {"stage": "on_scene"}),
    "area_outage": ("NETWORK_OUTAGE", {"duration_min": 40, "n_peers": 3, "lag_min": 0}),
    "area_outage_unlisted": ("NETWORK_OUTAGE", {"duration_min": 40, "n_peers": 3, "lag_min": 20}),
    "planned_maintenance": ("NETWORK_OUTAGE", {"duration_min": 25, "n_peers": 3, "planned": True}),
    "carrier_failover": ("CARRIER_FAILOVER", {"duration_min": 20}),
    "indoor_gap": ("INDOOR", {"duration_min": 10}),
    "device_fault": ("DEVICE_FAULT", {"duration_min": 30}),
    "duress_in_dead_zone": ("DURESS_IN_GAP", {"duration_min": 15, "expected_min": 15, "press_after_min": 3}),
    "blackspot_overrun": ("DEAD_ZONE", {"duration_min": 25, "expected_min": 12, "route_known": False}),
    "duress_indoor_relay": ("DURESS_INDOOR", {"duration_min": 12, "press_after_min": 3}),
    "duress_thick_concrete": ("DURESS_INDOOR", {"duration_min": 15, "press_after_min": 3, "near_mdt": False,
                                                "radio_duress": True, "gwn_ok": True}),
    "duress_basement": ("DURESS_INDOOR", {"duration_min": 40, "press_after_min": 3, "near_mdt": False,
                                          "radio_duress": True, "gwn_ok": False}),
    "mdt_app_frozen": ("APP_FAULT", {"duration_min": 25, "moving": True}),
    "long_job_indoors": ("INDOOR", {"duration_min": 35, "job": "cardiac_arrest"}),
    "learned_gap": ("DEAD_ZONE", {"duration_min": 12, "gap_known": False, "priors": 2}),
    "first_time_gap": ("DEAD_ZONE", {"duration_min": 12, "gap_known": False, "priors": 0}),
    "first_time_gap_abrupt": ("DEAD_ZONE", {"duration_min": 12, "gap_known": False, "priors": 0, "fade": False}),
    "crew_calls_in_ok": ("DEAD_ZONE", {"duration_min": 12, "gap_known": False, "priors": 0, "fade": False,
                                       "called_in_min": 4}),
    "single_officer_indoors": ("INDOOR", {"duration_min": 22, "job": "fall", "single_officer": True}),
    "crash_in_weak_signal": ("INCIDENT", {"weak_signal": True}),
    "crash_during_5g_outage": ("INCIDENT", {"partial_outage": True}),
    "duress_open_sky": ("DURESS_IN_GAP", {"duration_min": 20, "expected_min": 20, "press_after_min": 3, "sky": "open"}),
    "duress_under_trees": ("DURESS_IN_GAP", {"duration_min": 20, "expected_min": 20, "press_after_min": 3, "sky": "covered"}),
    "stale_location": ("DEAD_ZONE", {"duration_min": 10, "stale_location": True}),
    "vehicle_leaves_without_crew": ("GEOFENCE", {"kind": "vehicle_taken"}),
    "arrives_then_speeds_away": ("GEOFENCE", {"kind": "flee", "arrived_min": 3}),
    "leaves_scene_no_status": ("GEOFENCE", {"kind": "no_status", "arrived_min": 25}),
    "officer_wanders_from_scene": ("GEOFENCE", {"kind": "wander"}),
}


def reset_ids() -> None:
    """Restart the test-number sequence so runs are repeatable regardless of what ran before."""
    _seq[0] = 61412340001


def scenario(name: str) -> Incident:
    reset_ids()
    truth, params = SCENARIOS[name]
    return make_incident(truth, params, name)


def random_incident(rng: random.Random, assumptions: dict | None = None) -> Incident:
    """``assumptions`` (for sensitivity checks): fade_share (default 0.8), scene_factor (default 1.0:
    real on-scene times relative to what the classifier assumes)."""
    asm = {"fade_share": 0.8, "scene_factor": 1.0, **(assumptions or {})}
    """Sample an incident with realistic noise: coverage layer gets durations wrong, some gaps are
    unknown, acknowledgements are missed, outage listings lag, locations go missing."""
    truth = rng.choices(TRUTHS, weights=[30, 15, 15, 10, 10, 10, 10, 6, 8])[0]
    p: dict[str, Any] = {"stale_location": rng.random() < 0.15}
    if truth in ("DEAD_ZONE", "DURESS_IN_GAP"):
        d = rng.randint(4, 25)
        p.update(duration_min=d, expected_min=max(2, round(d * rng.uniform(0.7, 1.3))),
                 acked=rng.random() < 0.7, gap_known=rng.random() < 0.75,
                 priors=rng.choices([0, 1, 2, 3], weights=[35, 25, 25, 15])[0],
                 fade=rng.random() < asm["fade_share"],         # assumed: most blackspots fade in
                 route_known=rng.random() < 0.8, exit_error_min=round(d * rng.uniform(-0.2, 0.2)))
        if truth == "DURESS_IN_GAP":
            p["press_after_min"] = rng.randint(1, max(1, d - 1))
            p["sky"] = rng.choices(["open", "covered", "none"], weights=[45, 35, 20])[0]
            p.update(radio_duress=rng.random() < 0.6, gwn_ok=rng.random() < 0.85)
    elif truth == "INDOOR":
        job = rng.choices(list(JOB_TYPICAL_MIN), weights=[35, 25, 15, 25])[0]
        p.update(job=job, duration_min=max(4, round(JOB_TYPICAL_MIN[job] * rng.uniform(0.4, 1.5) * asm["scene_factor"])))
    elif truth == "DURESS_INDOOR":
        job = rng.choices(list(JOB_TYPICAL_MIN), weights=[35, 25, 15, 25])[0]
        d = max(6, round(JOB_TYPICAL_MIN[job] * rng.uniform(0.4, 1.5) * asm["scene_factor"]))
        p.update(job=job, duration_min=d, press_after_min=rng.randint(1, d - 1), near_mdt=rng.random() < 0.6,
                 radio_duress=rng.random() < 0.6, gwn_ok=rng.random() < 0.75)
    elif truth == "APP_FAULT":
        p.update(duration_min=rng.randint(5, 40), moving=rng.random() < 0.6,
                 drive_min=rng.randint(8, 20), move_east_m=rng.randint(-4000, 4000), move_north_m=rng.randint(-4000, 4000))
    elif truth == "NETWORK_OUTAGE":
        p.update(duration_min=rng.randint(15, 60), n_peers=rng.randint(2, 5), lag_min=rng.randint(0, 20),
                 planned=rng.random() < 0.3)
    elif truth in ("DEVICE_FAULT", "CARRIER_FAILOVER"):
        p.update(duration_min=rng.randint(5, 40))
    elif truth == "INCIDENT":
        p.update(stage=rng.choice(["en_route", "on_scene", "transporting"]), in_learned_gap=rng.random() < 0.15,
                 weak_signal=rng.random() < 0.15,               # assumed: some crashes happen in weak coverage
                 partial_outage=rng.random() < 0.2)             # assumed: unrelated 5G-only outage listed nearby
    return make_incident(truth, p)
