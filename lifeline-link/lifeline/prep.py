"""Before the gap: warn the crew and pre-load the job pack.

The look-ahead uses OUR coverage layer (simulated, learned from device logs), because none of
the four Telstra APIs predict coverage. Network Availability adds any planned or current outage
in the area. Job packs are reference material only: no patient records are cached.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from . import geo
from .models import AvailabilityResult, KnownGap, LatLon, OutageStatus

JOB_PACKS: dict[str, list[str]] = {
    "fall": ["Falls / head-injury clinical practice guideline", "Spinal precautions checklist",
             "Address access notes and hazards", "Nearest hospital and helipad", "Offline map tiles"],
    "chest_pain": ["Chest pain / ACS clinical practice guideline", "12-lead ECG transmission fallback steps",
                   "Nearest PCI-capable hospital", "Offline map tiles"],
    "cardiac_arrest": ["Cardiac arrest / resuscitation clinical practice guideline", "Defibrillator and drug dose quick reference",
                       "Address access notes and hazards", "Nearest PCI-capable hospital", "Offline map tiles"],
    "general": ["Address access notes and hazards", "Nearest hospital", "Offline map tiles"],
}


@dataclass
class PreGapWarning:
    crew_id: str
    gap: KnownGap
    eta: timedelta                 # time until the crew enters the gap
    pack: list[str]
    outage_note: str | None
    exit_eta: timedelta | None = None   # time until the crew is out the other side (route + speed)

    def message(self) -> str:
        inside = self.exit_eta - self.eta if self.exit_eta is not None else self.gap.expected_duration
        m = (f"Coverage gap in about {int(self.eta.total_seconds() // 60)} min, "
             f"no signal for about {max(1, round(inside.total_seconds() / 60))} min. "
             f"Job pack pre-loaded ({len(self.pack)} items). Tap to acknowledge.")
        return m + (f" {self.outage_note}" if self.outage_note else "")


def check_upcoming_gap(crew_id: str, route: Sequence[LatLon], speed_mps: float, gaps: Sequence[KnownGap],
                       job_type: str = "general", lookahead: timedelta = timedelta(minutes=15),
                       availability: AvailabilityResult | None = None, step_m: float = 50.0) -> PreGapWarning | None:
    """Walk the remaining route; return a warning for the first known gap within ``lookahead``,
    with the time to enter it and the time to come out the other side (from route and speed)."""
    v = max(speed_mps, 0.1)
    samples: list[tuple[float, LatLon]] = []
    travelled = 0.0
    for a, b in zip(route, route[1:]):
        seg = geo.haversine_m(a, b)
        n = max(1, int(seg // step_m))
        for i in range(n + 1):
            frac = i / n
            samples.append((travelled + seg * frac,
                            LatLon(a.lat + (b.lat - a.lat) * frac, a.lon + (b.lon - a.lon) * frac)))
        travelled += seg
    max_dist = v * lookahead.total_seconds()
    for k, (d, p) in enumerate(samples):
        if d > max_dist:
            return None
        for g in gaps:
            if geo.haversine_m(p, g.center) <= g.radius_m:
                exit_d = next((d2 for d2, p2 in samples[k:] if geo.haversine_m(p2, g.center) > g.radius_m), None)
                note = None
                if availability and availability.status in (OutageStatus.CURRENT_PLANNED,
                                                            OutageStatus.CURRENT_UNPLANNED,
                                                            OutageStatus.PLANNED_UPCOMING):
                    note = f"Telstra also lists a {availability.status.value.replace('_', ' ')} outage in {availability.query.suburb}."
                return PreGapWarning(crew_id, g, timedelta(seconds=d / v),
                                     JOB_PACKS.get(job_type, JOB_PACKS["general"]), note,
                                     timedelta(seconds=exit_d / v) if exit_d is not None else None)
    return None
