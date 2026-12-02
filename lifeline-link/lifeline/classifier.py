"""Silent-crew classifier: deterministic rules, explainable output.

Answers one question for the dispatcher: "this crew has gone quiet — why, and what now?"

Design rules
- Duress always wins: URGENT regardless of what the network says.
- Never "safe": EXPECTED_QUIET always carries a deadline and escalates when it passes.
- Missing evidence is never evidence of wrongdoing, and never evidence of safety.
- Errors caused by our own requests become system alerts, never crew verdicts.
- If the network evidence is missing entirely, fall back to the plain check-in timer.
- The rules decide; any AI layer may only rephrase ``reasons`` for the dispatcher.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from . import geo
from .models import (AvailabilityResult, DuressSignal, ErrorCategory, GpsFix, KnownGap, LatLon, LocationResult,
                     OutageStatus, VerificationResult, VerificationVerdict)
from .timeutil import local


class Verdict(str, Enum):
    OK = "ok"                                # all devices reporting
    EXPECTED_QUIET = "expected_quiet"        # known gap / indoor: wait, with a deadline
    NETWORK_EVENT = "network_event"          # area-level outage: one area alert, no crew alarm
    DEVICE_OR_BEARER = "device_or_bearer"    # one device or carrier down, crew still reachable
    REVIEW = "review"                        # evidence contradicts itself: a human should look
    NEEDS_ATTENTION = "needs_attention"      # unexplained silence or expired window: escalate
    URGENT = "urgent"                        # duress received


ESCALATING = {Verdict.NEEDS_ATTENTION, Verdict.URGENT}

LABEL = {
    Verdict.OK: "Reporting",
    Verdict.EXPECTED_QUIET: "Expected-quiet",
    Verdict.NETWORK_EVENT: "Network event",
    Verdict.DEVICE_OR_BEARER: "Device or carrier issue",
    Verdict.REVIEW: "Needs review",
    Verdict.NEEDS_ATTENTION: "Needs attention",
    Verdict.URGENT: "URGENT — duress",
}

ACTION = {
    Verdict.OK: "No action.",
    Verdict.EXPECTED_QUIET: "Wait; reassess at the deadline.",
    Verdict.NETWORK_EVENT: "Raise one area alert; use radio as the fallback channel.",
    Verdict.DEVICE_OR_BEARER: "Log a device ticket; crew reachable on another device or carrier.",
    Verdict.REVIEW: "Dispatcher to check the evidence and try the crew by radio.",
    Verdict.NEEDS_ATTENTION: "Radio check now; prepare nearest-unit dispatch.",
    Verdict.URGENT: "Dispatch nearest unit to last known location now.",
}


@dataclass
class ClassifierConfig:
    fresh_s: int = 90                              # heartbeat older than this = silent
    gap_buffer: timedelta = timedelta(minutes=5)   # added to a known gap's expected duration (fallback)
    use_exit_eta: bool = True                      # deadline from route + speed when available
    exit_buffer: timedelta = timedelta(minutes=3)  # minimum margin after the estimated exit time
    exit_buffer_frac: float = 0.25                 # plus this share of the expected time inside the gap
    app_window: timedelta = timedelta(minutes=30)  # app silent but SIM on the network: give it the check-in interval
    attached_after_s: int = 60                     # network fix this much newer than the app's last report
    indoor_window: timedelta = timedelta(minutes=15)   # used when job windows are off or the job type is unknown
    use_job_windows: bool = True
    # Typical minutes on scene by job type (ASSUMED; confirm with paramedics). Window = typical x job_window_factor.
    job_scene_min: dict = field(default_factory=lambda: {"fall": 20, "chest_pain": 25, "cardiac_arrest": 40,
                                                         "general": 20})
    job_window_factor: float = 1.25
    scene_extend: timedelta = timedelta(minutes=5)     # extension after a FRESH scene check confirms the device
    use_heartbeat_peers: bool = True                   # spot area outages from our own data without LoC
    use_app_fallback: bool = True                      # without Location Retrieval: frozen app -> needs review
    outage_needs_all_tech: bool = True                 # a listed outage only explains a silence if it covers
    device_technologies: tuple = ("4G", "5G")          # every technology the crew devices can use (assumed 4G + 5G)
    # Signal log kept by the CREW PHONE APP (paramedics told us the MDT does not log signal strength):
    # a signal that fades before the drop suggests a blackspot; an abrupt drop suggests a crash.
    use_signal_fade: bool = True
    # Scene geofence (device GPS, cross-checked with Location Verification). All three are assumptions.
    scene_fence_m: float = 300.0
    flee_speed_kmh: float = 60.0
    just_arrived: timedelta = timedelta(minutes=10)
    called_in_hold: timedelta = timedelta(minutes=30)  # a crew's "we're OK" phone call holds for one check-in interval
    single_officer_factor: float = 0.6                 # single-officer crews: on-scene and new-blackspot windows shortened
    fade_window: timedelta = timedelta(minutes=12)     # how long a probable new blackspot is given
    fade_min_drop_db: float = 15.0
    fade_last_dbm: float = -110.0
    moving_hold: timedelta = timedelta(minutes=15)     # frozen app: a moving vehicle is being driven
    hb_peer_conf_penalty: float = 0.15
    network_window: timedelta = timedelta(minutes=30)
    peer_threshold: int = 2                        # other crews lost in the same area
    stale_location_s: int = 300
    partial_match_min: int = 50                    # PARTIAL below this counts as weak support
    review_threshold: float = 0.6
    fallback_timer: timedelta = timedelta(minutes=30)   # the service's check-in interval


@dataclass
class Evidence:
    crew_id: str
    now: datetime
    job_stage: str                                  # en_route | on_scene | transporting | available
    mdt_last_hb: datetime | None                    # last heartbeat on ANY bearer
    mdt_last_bearer: str | None                     # "telstra" | "other"
    has_phone: bool
    phone_last_hb: datetime | None
    job_type: str = "general"
    # Telstra signals (None = API disabled or no data)
    mdt_telstra_lost_at: datetime | None = None     # Loss of Connectivity
    phone_telstra_lost_at: datetime | None = None
    loc_enabled: bool = True
    peer_losses: int | None = None                  # other crews in the same suburb currently lost (LoC)
    hb_peers: int = 0                               # other crews in the suburb whose reports stopped at the same time (ours)
    availability: AvailabilityResult | None = None  # Network Availability
    location: LocationResult | None = None          # Location Retrieval
    verification: VerificationResult | None = None  # Location Verification
    # our own layers (simulated)
    known_gap: KnownGap | None = None
    gap_exit_eta: datetime | None = None            # when the crew should leave the gap (route + speed, ours)
    gap_acknowledged: bool = False
    last_gps: GpsFix | None = None                  # GPS from the most recent heartbeat on any crew device
    scene: LatLon | None = None                     # scene address for the current job (geofence centre)
    arrived_at: datetime | None = None              # when the crew marked on scene
    mdt_gps: GpsFix | None = None                   # vehicle position from its last report
    phone_gps: GpsFix | None = None                 # crew phone position from its last report
    vehicle_speed_kmh: float | None = None          # from the vehicle's last two GPS fixes
    signal_last_dbm: float | None = None            # signal strength in the crew phone app's last report (ours)
    signal_drop_db: float | None = None             # fall in signal over the 2 minutes before that report
    net_last_moved: datetime | None = None          # last time network fixes showed the vehicle moving
    duress: DuressSignal | None = None
    radio: str | None = None                        # "answered" | "no_answer" | None (dispatcher input)
    called_in: bool = False                         # crew phoned in to say they're OK, within called_in_hold (dispatcher input)
    single_officer: bool = False                    # one paramedic on this crew
    system_alerts: list[str] = field(default_factory=list)


@dataclass
class Assessment:
    crew_id: str
    at: datetime
    verdict: Verdict
    confidence: float
    reasons: list[str]
    deadline: datetime | None = None
    system_alerts: list[str] = field(default_factory=list)
    detail: str | None = None       # e.g. "planned maintenance" / "unplanned outage" for a network event

    @property
    def label(self) -> str:
        return LABEL[self.verdict] + (f" · {self.detail}" if self.detail else "")

    @property
    def escalated(self) -> bool:
        return self.verdict in ESCALATING

    @property
    def needs_human_review(self) -> bool:
        return self.verdict is Verdict.REVIEW or self.confidence < ClassifierConfig().review_threshold

    def summary(self) -> str:
        """Templated one-liner for the dispatcher card (an LLM may rephrase, never decide)."""
        conf = "high" if self.confidence >= 0.8 else "medium" if self.confidence >= 0.6 else "low"
        dl = f" Reassess at {local(self.deadline, '%H:%M')}." if self.deadline and self.verdict not in ESCALATING else ""
        return f"{self.crew_id} — {self.label} (confidence: {conf}). {ACTION[self.verdict]}{dl}"


def _fresh(t: datetime | None, now: datetime, cfg: ClassifierConfig) -> bool:
    return t is not None and (now - t).total_seconds() <= cfg.fresh_s


def _mins(td: timedelta) -> str:
    return f"{int(td.total_seconds() // 60)} min"


def _ago(td: timedelta) -> str:
    return "just now" if td.total_seconds() < 60 else f"{_mins(td)} ago"


def best_position(ev: Evidence) -> tuple[str, LatLon | None]:
    """Where to send help, and why, from duress GPS, heartbeat GPS and the Telstra network fix."""
    now = ev.now
    net = ev.location if (ev.location is not None and ev.location.available) else None
    if ev.duress is not None and ev.duress.pressed_gps is not None:
        g = ev.duress.pressed_gps
        return (f"Send help to the GPS position recorded with the duress press (±{int(g.accuracy_m)} m, "
                f"{_mins(now - g.at)} old)."), g.pos
    gps = ev.last_gps
    if gps is None and net is None:
        return "No position available; use the job address.", None
    if gps is None:
        return (f"Best position: Telstra network fix ±{int(net.area.worst_case_radius_m)} m, "
                f"{_mins(timedelta(seconds=net.age_s or 0))} old."), net.area.centroid
    gps_age = now - gps.at
    if net is not None and net.last_location_time is not None \
            and (net.last_location_time - gps.at).total_seconds() > 60 \
            and not geo.point_in_area(gps.pos, net.area):
        moved = geo.haversine_m(gps.pos, net.area.centroid)
        return (f"The crew has moved about {moved / 1000:.1f} km since the last GPS fix ({_mins(gps_age)} old): "
                f"the fresher Telstra network fix (±{int(net.area.worst_case_radius_m)} m, "
                f"{_mins(timedelta(seconds=net.age_s or 0))} old) is the better position."), net.area.centroid
    agree = (" Telstra network fix agrees." if net is not None and geo.point_in_area(gps.pos, net.area) else "")
    src = {"mdt": "the vehicle MDT", "phone": "the crew phone"}.get(gps.device, "a crew device")
    where = " The crew may be in a building near the vehicle." if gps.device == "mdt" and ev.job_stage == "on_scene" \
        and ev.has_phone and not _fresh(ev.phone_last_hb, now, ClassifierConfig()) else ""
    return (f"Best position: last GPS fix from {src}, ±{int(gps.accuracy_m)} m, {_mins(gps_age)} old.{agree}{where}"), gps.pos


def _geofence(ev: Evidence, cfg: ClassifierConfig, mdt_ok: bool, phone_ok: bool):
    """Scene geofence for crews marked on scene: the vehicle or the crew phone leaving it with no status
    update. Returns (verdict, confidence, reasons) or None. Advisory: it prompts a check, it accuses no one."""
    if ev.scene is None or ev.job_stage != "on_scene":
        return None
    f = cfg.scene_fence_m
    veh = geo.haversine_m(ev.mdt_gps.pos, ev.scene) if mdt_ok and ev.mdt_gps else None
    ph = geo.haversine_m(ev.phone_gps.pos, ev.scene) if phone_ok and ev.phone_gps else None
    v = ev.verification
    net = ([("Location Verification (Telstra network geofence) also places the device outside the scene area.")]
           if v is not None and v.verdict is VerificationVerdict.FALSE else [])
    if veh is not None and veh > f:
        speed = ev.vehicle_speed_kmh or 0.0
        base = (f"The vehicle is {int(veh)} m from the scene, outside the {int(f)} m geofence, moving at "
                f"{int(speed)} km/h, with no status update from the crew.")
        if ph is not None and ph <= f:
            return (Verdict.NEEDS_ATTENTION, 0.85 + 0.1 * bool(net),
                    [base, "The crew phone is still at the scene, so the vehicle is moving without the crew."] + net)
        since = (ev.now - ev.arrived_at) if ev.arrived_at else None
        if speed >= cfg.flee_speed_kmh and since is not None and since <= cfg.just_arrived:
            return (Verdict.NEEDS_ATTENTION, 0.75 + 0.1 * bool(net),
                    [base, f"It arrived only {_mins(since)} ago and has left at speed. Check the crew is safe."] + net)
        return (Verdict.REVIEW, 0.6 + 0.1 * bool(net),
                [base, "The crew may have left for hospital without updating their status. Confirm by radio."] + net)
    if ph is not None and ph > f:
        solo = ev.single_officer
        return (Verdict.NEEDS_ATTENTION if solo else Verdict.REVIEW, (0.7 if solo else 0.6) + 0.1 * bool(net),
                [f"The crew phone is {int(ph)} m from the scene, outside the {int(f)} m geofence, while the vehicle "
                 f"is still there.", "Single-officer crew: check on them now." if solo else
                 "The officer may have moved away from the scene. Confirm by radio."] + net)
    return None


def classify(ev: Evidence, cfg: ClassifierConfig | None = None) -> Assessment:
    a = _classify(ev, cfg or ClassifierConfig())
    if a.verdict in ESCALATING:
        a.reasons.append(best_position(ev)[0])
    return a


def _classify(ev: Evidence, cfg: ClassifierConfig) -> Assessment:
    now = ev.now
    alerts = list(ev.system_alerts)
    for res in (ev.availability, ev.location, ev.verification):
        err = getattr(res, "error", None)
        if err is not None and err.category is ErrorCategory.AUTH:
            alerts.append(f"System fault: {err.api} rejected our credentials ({err.code}). Renew the token; "
                          f"this is not crew evidence.")
        elif err is not None and err.is_client_bug:
            alerts.append(f"System fault: {err.api} rejected our request ({err.code}). Fix the integration; "
                          f"this is not crew evidence.")

    def out(verdict, conf, reasons, deadline=None, detail=None):
        return Assessment(ev.crew_id, now, verdict, round(max(0.0, min(1.0, conf)), 2), reasons, deadline, alerts,
                          detail)

    # 1. Duress overrides everything.
    if ev.duress is not None:
        d = ev.duress
        dev = {"phone": "crew phone", "mdt": "vehicle MDT", "radio": "crew radio"}.get(d.device, d.device)
        r = [f"Duress pressed {local(d.pressed_at)} on the {dev}, received {local(d.delivered_at)}."]
        late = d.delivered_at - d.pressed_at
        if d.path == "gwn_radio":
            r.append("Radio emergency received over GWN (simulated input: needs integration with the radio "
                     "dispatch system). The mobile paths had not got through.")
        elif d.path == "relay":
            r.append("The phone had no signal, so it passed the alert to the vehicle MDT over a short-range "
                     "Bluetooth/Wi-Fi link.")
        elif d.path == "satellite":
            r.append(f"No mobile coverage, so the phone sent it as a satellite text ({_mins(late)} delivery).")
        elif d.path == "queued":
            r.append(f"Queued while out of coverage and sent when signal returned, {_mins(late)} after the press.")
        if late > timedelta(seconds=60):
            r.append("The position at the time of the press is the best location to send help to.")
        return out(Verdict.URGENT, 1.0, r)

    # A Loss of Connectivity event newer than the last Telstra heartbeat marks the device silent
    # straight away, before its heartbeat goes stale (earlier detection) — unless the device is
    # still reporting over its backup carrier (failover).
    mdt_fresh = _fresh(ev.mdt_last_hb, now, cfg) and not (ev.mdt_telstra_lost_at and ev.mdt_last_bearer == "telstra")
    phone_fresh = (_fresh(ev.phone_last_hb, now, cfg) and not ev.phone_telstra_lost_at) if ev.has_phone else None

    # 1b. Scene geofence: a reporting device has left the scene with no status update.
    fence = _geofence(ev, cfg, mdt_fresh, phone_fresh is True)
    if fence is not None:
        return out(*fence)

    # 2. Everyone reporting.
    if mdt_fresh and phone_fresh is not False:
        if ev.mdt_last_bearer == "other":
            r = ["MDT reporting via its backup carrier"
                 + (" while Loss of Connectivity reports its Telstra SIM lost" if ev.mdt_telstra_lost_at else "")
                 + ". Carrier failover, not a crew issue."]
            return out(Verdict.DEVICE_OR_BEARER, 0.9, r)
        return out(Verdict.OK, 1.0, ["All crew devices reporting."])

    # 3. Dispatcher radio check result.
    if ev.radio == "no_answer":
        return out(Verdict.NEEDS_ATTENTION, 0.9, ["Devices silent and the crew did not answer a radio check."])

    # 3b. The crew phoned in to say they're OK (paramedics do this when they lose signal). Holds for one
    # check-in interval; the dispatch system clears the flag after that and the normal rules resume.
    if ev.called_in:
        return out(Verdict.EXPECTED_QUIET, 0.9, [
            "The crew phoned in to say they are OK (dispatcher entry).",
            f"Devices are still silent. Holding for up to {_mins(cfg.called_in_hold)} from the call, then reassess."])

    reasons: list[str] = []
    radio_ok = ev.radio == "answered"
    if radio_ok:
        reasons.append("Crew answered a radio check.")
    solo = cfg.single_officer_factor if ev.single_officer else 1.0

    loc = ev.location
    loc_penalty = 0.0
    if loc is not None:
        if not loc.available:
            cat = loc.error.category if loc.error else ErrorCategory.UNKNOWN
            reasons.append(f"Network location unavailable ({loc.error.code if loc.error else 'unknown'}).")
            if cat in (ErrorCategory.NOT_ELIGIBLE, ErrorCategory.NOT_MONITORED):
                reasons.append("Device not visible to the Telstra network (another carrier or not authorised).")
            loc_penalty = 0.1
        elif loc.age_s is not None and loc.age_s > cfg.stale_location_s:
            reasons.append(f"Last network location is {int(loc.age_s // 60)} min old (±{int(loc.area.worst_case_radius_m)} m).")
            loc_penalty = 0.05

    # 4. Vehicle reporting, phone silent: indoor / away from the vehicle?
    if mdt_fresh and phone_fresh is False:
        silent_since = ev.phone_last_hb or now
        v = ev.verification
        window = cfg.indoor_window
        typical = cfg.job_scene_min.get(ev.job_type) if cfg.use_job_windows else None
        if typical:
            window = timedelta(minutes=typical * cfg.job_window_factor)
            reasons.append(f"{ev.job_type.replace('_', ' ').capitalize()} jobs typically take about {typical} min "
                           f"on scene (assumed); allowing {_mins(window)}.")
        if ev.single_officer:
            window = window * solo
            reasons.append(f"Single-officer crew, alone with the patient: window shortened to {_mins(window)} "
                           f"so a check-in is prompted sooner.")
        deadline = silent_since + window
        # A scene check only extends the window if the network fix is newer than the silence.
        if v is not None and v.verdict in (VerificationVerdict.TRUE, VerificationVerdict.PARTIAL) \
                and v.last_location_time is not None and v.last_location_time > silent_since:
            ext = v.last_location_time + cfg.scene_extend
            if ext > deadline:
                deadline = ext
                reasons.append(f"Fresh scene check at {local(v.last_location_time, '%H:%M')} extends the window.")
        if ev.job_stage == "on_scene" and v is not None and v.verdict is VerificationVerdict.TRUE:
            reasons.insert(0, "Vehicle MDT reporting; crew phone silent while on scene.")
            reasons.append("Location Verification: device within the scene area.")
            return _with_deadline(out(Verdict.EXPECTED_QUIET, 0.85 - loc_penalty, reasons, deadline), cfg)
        if ev.job_stage == "on_scene" and v is not None and v.verdict is VerificationVerdict.PARTIAL:
            reasons.insert(0, "Vehicle MDT reporting; crew phone silent while on scene.")
            reasons.append(f"Location Verification: partly in scene area (match {v.match_rate}%).")
            conf = 0.75 if (v.match_rate or 0) >= cfg.partial_match_min else 0.6
            return _with_deadline(out(Verdict.EXPECTED_QUIET, conf - loc_penalty, reasons, deadline), cfg)
        if ev.job_stage == "on_scene" and v is not None and v.verdict is VerificationVerdict.FALSE:
            reasons.insert(0, "Crew phone silent and Location Verification places it outside the scene area.")
            return out(Verdict.REVIEW, 0.5, reasons, deadline)
        reasons.insert(0, "Vehicle MDT reporting; crew phone silent.")
        if ev.job_stage == "on_scene":
            reasons.append("Scene check unavailable — likely indoors but unconfirmed.")
            return _with_deadline(out(Verdict.EXPECTED_QUIET, 0.55 - loc_penalty, reasons, deadline), cfg)
        return _with_deadline(out(Verdict.DEVICE_OR_BEARER, 0.6 - loc_penalty, reasons, deadline), cfg)

    # 5. Vehicle silent, phone reporting.
    if not mdt_fresh and phone_fresh:
        reasons.insert(0, "Vehicle MDT silent; crew phone still reporting, so the crew is reachable.")
        return out(Verdict.DEVICE_OR_BEARER, 0.85, reasons)

    # 6. Everything silent.
    lost = [t for t in (ev.mdt_telstra_lost_at, ev.phone_telstra_lost_at) if t]
    silent_since = min(lost) if lost else max([t for t in (ev.mdt_last_hb, ev.phone_last_hb) if t] or [now])
    av = ev.availability
    outage = av is not None and av.status in (OutageStatus.CURRENT_PLANNED, OutageStatus.CURRENT_UNPLANNED)
    partial_note = None
    if outage and cfg.outage_needs_all_tech:
        out_techs = {o.technology for o in av.active_outages(now) if o.technology}
        still_up = [t for t in cfg.device_technologies if t not in out_techs]
        if out_techs and still_up:
            # e.g. a 5G-only outage: devices fall back to 4G, so it can't explain a silence by itself.
            outage = False
            partial_note = (f"Network Availability lists a current {'/'.join(sorted(out_techs))}-only outage in "
                            f"{av.query.suburb}. Devices can fall back to {'/'.join(still_up)}, so it doesn't "
                            f"explain the silence by itself.")
            reasons.append(partial_note)
    peers = ev.peer_losses or 0
    corr = peers >= cfg.peer_threshold
    hb_corr = (not ev.loc_enabled) and cfg.use_heartbeat_peers and ev.hb_peers >= cfg.peer_threshold
    any_network_evidence = av is not None or ev.loc_enabled or ev.known_gap is not None or loc is not None

    if not any_network_evidence:
        # Fail-safe: behave like the plain check-in timer.
        if now - silent_since >= cfg.fallback_timer:
            return out(Verdict.NEEDS_ATTENTION, 0.7, [f"No network evidence available; silent for "
                                                      f"{_mins(now - silent_since)} (fallback timer)."])
        return out(Verdict.REVIEW, 0.4, ["No network evidence available; waiting on the fallback timer."],
                   silent_since + cfg.fallback_timer)

    # The app has stopped reporting, but the Telstra network still sees the SIM: Location Retrieval
    # returns a fix newer than the app's last report, and Loss of Connectivity reports no loss.
    if loc is not None and loc.available and loc.last_location_time is not None and not lost:
        last_report = max([t for t in (ev.mdt_last_hb, ev.phone_last_hb) if t] or [now])
        if (loc.last_location_time - last_report).total_seconds() > cfg.attached_after_s:
            reasons.insert(0, f"The crew app has sent nothing since {local(last_report)}, but the Telstra network "
                              f"located the device {_ago(timedelta(seconds=loc.age_s or 0))} (Location "
                              f"Retrieval), so its SIM is still on the network.")
            if ev.loc_enabled:
                reasons.insert(1, "Loss of Connectivity reports no loss for this SIM.")
            reasons.append("Likely the app or the device software, not the network or the crew. Confirm by radio.")
            deadline = last_report + cfg.app_window
            if ev.net_last_moved is not None and ev.net_last_moved + cfg.moving_hold > deadline:
                deadline = ev.net_last_moved + cfg.moving_hold
                reasons.append(f"Network fixes show the vehicle moving as recently as "
                               f"{local(ev.net_last_moved, '%H:%M')}, so someone is driving it.")
            reasons.append(best_position(ev)[0])
            return _with_deadline(out(Verdict.DEVICE_OR_BEARER, 0.75 if ev.loc_enabled else 0.65, reasons,
                                      deadline), cfg)
    # Fallback when Location Retrieval is unavailable: the app went quiet, yet Loss of Connectivity has
    # reported no SIM loss for longer than its usual delay. Weaker evidence, so a human reviews it.
    if cfg.use_app_fallback and (loc is None or not loc.available) and ev.loc_enabled and not lost:
        last_report = max([t for t in (ev.mdt_last_hb, ev.phone_last_hb) if t] or [now])
        if now - last_report >= timedelta(minutes=2) and ev.known_gap is None and not outage:
            reasons.insert(0, f"The crew app has sent nothing since {local(last_report)}, and Loss of Connectivity has "
                              f"reported no SIM loss. Possibly the app rather than the network.")
            reasons.append("Location Retrieval can't confirm it right now. Confirm by radio.")
            return _with_deadline(out(Verdict.REVIEW, 0.5, reasons, last_report + cfg.app_window), cfg)

    if outage or corr or hb_corr:
        if outage:
            active = av.active_outages(now)
            kind = "unplanned" if av.status is OutageStatus.CURRENT_UNPLANNED else "planned"
            techs = ", ".join(sorted({o.technology for o in active if o.technology})) or "mobile"
            reasons.insert(0, f"Network Availability lists a current {kind} {techs} outage in {av.query.suburb}.")
            ends = [o.end for o in active if o.end]
            deadline = (max(ends) + cfg.gap_buffer) if ends else silent_since + cfg.network_window
            detail = "planned maintenance" if kind == "planned" else "unplanned outage"
            if kind == "planned" and ends:
                reasons.append(f"Maintenance is scheduled to end at {local(max(ends), '%H:%M')}.")
        else:
            deadline = silent_since + cfg.network_window
            detail = "outage not yet listed"
            reasons.insert(0, "No outage listed yet — the outage feed can lag.")
        if corr:
            reasons.append(f"{peers} other crews in the same area lost Telstra connectivity at the same time.")
        elif hb_corr:
            reasons.append(f"{ev.hb_peers} other crews in the same area stopped reporting at the same time. Loss of "
                           f"Connectivity is unavailable, so this is from our own crew data.")
        conf = 0.95 if (outage and corr) else 0.8 if outage else 0.7
        if hb_corr and not corr and not outage:
            conf -= cfg.hb_peer_conf_penalty
        return _with_deadline(out(Verdict.NETWORK_EVENT, conf - loc_penalty, reasons, deadline, detail), cfg)

    if ev.known_gap is not None:
        g = ev.known_gap
        if g.learned_from:
            reasons.insert(0, f"Last position is inside gap {g.gap_id}, learned from {g.learned_from} earlier crew "
                              f"silences here that each ended with the crew reporting again nearby "
                              f"(typically ~{_mins(g.expected_duration)}).")
        else:
            reasons.insert(0, f"Last position is inside known coverage gap {g.gap_id} "
                              f"(typically ~{_mins(g.expected_duration)}; coverage layer is simulated).")
        if cfg.use_exit_eta and ev.gap_exit_eta is not None:
            inside = max(timedelta(0), ev.gap_exit_eta - silent_since)
            margin = cfg.exit_buffer + inside * cfg.exit_buffer_frac
            deadline = ev.gap_exit_eta + margin
            reasons.append(f"Expected out of the gap at {local(ev.gap_exit_eta, '%H:%M')}, from the route and "
                           f"current speed; allowing {_mins(margin)} extra for traffic and stops.")
        else:
            deadline = silent_since + g.expected_duration + cfg.gap_buffer
            reasons.append("No route on file, so the deadline uses the gap's typical length.")
        if ev.gap_acknowledged:
            reasons.append("Crew acknowledged the pre-gap warning.")
        conf = (0.85 if ev.gap_acknowledged else 0.7) + (0.1 if radio_ok else 0.0) - (0.1 if g.learned_from else 0.0)
        return _with_deadline(out(Verdict.EXPECTED_QUIET, conf - loc_penalty, reasons, deadline), cfg)

    # The crew phone app's signal log: driving into a blackspot fades the signal before it drops; a crash or a
    # destroyed device stops a normal signal abruptly. A fade suggests a blackspot not yet on the map.
    if cfg.use_signal_fade and ev.signal_drop_db is not None and ev.signal_last_dbm is not None \
            and ev.signal_drop_db >= cfg.fade_min_drop_db and ev.signal_last_dbm <= cfg.fade_last_dbm:
        reasons.insert(0, f"Signal strength fell {int(ev.signal_drop_db)} dB to {int(ev.signal_last_dbm)} dBm in the "
                          f"2 minutes before the drop (crew phone signal log), as when driving into a blackspot. "
                          f"Not on the coverage map yet.")
        reasons.append("A crash or failure usually stops a normal signal abruptly instead. Recorded for learning.")
        if ev.single_officer:
            reasons.append("Single-officer crew: shorter window.")
        return _with_deadline(out(Verdict.EXPECTED_QUIET, 0.6 - loc_penalty + (0.1 if radio_ok else 0.0), reasons,
                                  silent_since + cfg.fade_window * solo), cfg)

    if radio_ok:
        reasons.insert(0, "All devices silent with no known explanation, but the crew answered by radio.")
        return out(Verdict.DEVICE_OR_BEARER, 0.7, reasons, silent_since + cfg.indoor_window)

    reasons.insert(0, "All devices silent in an area with no known coverage gap and no listed outage.")
    if av is not None and av.status is OutageStatus.NONE_LISTED:
        reasons.append("Outage feed lists nothing for this suburb.")
    if partial_note:
        reasons[0] = "All devices silent in an area with no known coverage gap and no outage that explains it."
    return out(Verdict.NEEDS_ATTENTION, 0.8 - loc_penalty, reasons)


def _with_deadline(a: Assessment, cfg: ClassifierConfig) -> Assessment:
    """An explanation only holds until its deadline; after that, escalate."""
    if a.deadline is not None and a.at > a.deadline and a.verdict in (
            Verdict.EXPECTED_QUIET, Verdict.NETWORK_EVENT, Verdict.DEVICE_OR_BEARER, Verdict.REVIEW):
        reasons = [f"Expected window ended {local(a.deadline, '%H:%M')} and the crew has not reappeared "
                   f"(was: {LABEL[a.verdict]})."] + a.reasons
        return Assessment(a.crew_id, a.at, Verdict.NEEDS_ATTENTION, 0.85, reasons, a.deadline, a.system_alerts)
    return a
