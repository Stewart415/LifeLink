"""Learning blackspots from crew silences (our coverage layer).

Every time a crew goes silent with no known explanation and later reports again nearby, that is
a candidate blackspot. Two or more such silences within ``CLUSTER_M`` of each other become a
learned gap, which then gives the next crew there a pre-gap warning and a deadline instead of an
alarm. Learned gaps are also the list to send to Telstra.

Guard against learning an emergency as a "blackspot": a silence only counts if it ended with
the crew reporting again within ``REAPPEAR_M`` of where it went quiet, with no duress and no
escalation. One silence is never enough.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

from . import geo
from .models import KnownGap, LatLon, Source

CLUSTER_M = 800.0
REAPPEAR_M = 3000.0
MIN_SILENCES = 2


@dataclass(frozen=True)
class SilenceRecord:
    pos: LatLon               # last GPS fix before the silence
    start: datetime
    end: datetime
    reappeared_at: LatLon     # first GPS fix after it
    duress: bool = False
    escalated: bool = False

    @property
    def safe(self) -> bool:
        return (not self.duress and not self.escalated
                and geo.haversine_m(self.pos, self.reappeared_at) <= REAPPEAR_M)


def learn_gaps(records: list[SilenceRecord], before: datetime | None = None) -> list[KnownGap]:
    """Cluster safe silences (that ended before ``before``) into learned gaps."""
    pts = [r for r in records if r.safe and (before is None or r.end <= before)]
    clusters: list[list[SilenceRecord]] = []
    for r in pts:
        for c in clusters:
            if geo.haversine_m(r.pos, c[0].pos) <= CLUSTER_M:
                c.append(r)
                break
        else:
            clusters.append([r])
    gaps = []
    for i, c in enumerate(cl for cl in clusters if len(cl) >= MIN_SILENCES):
        centre = LatLon(sum(r.pos.lat for r in c) / len(c), sum(r.pos.lon for r in c) / len(c))
        radius = max(500.0, max(geo.haversine_m(centre, r.pos) for r in c) + 300.0)
        dur = timedelta(seconds=median((r.end - r.start).total_seconds() for r in c))
        gaps.append(KnownGap(f"LEARNED-{i + 1}", centre, radius, dur, Source.SIMULATED, learned_from=len(c)))
    return gaps
