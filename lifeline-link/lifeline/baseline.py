"""The comparison everyone already has: a plain check-in timer.

The ambulance service's check-in interval is 30 minutes (per the paramedics we spoke to).
Escalate when the vehicle MDT has sent nothing for ``threshold`` minutes, or a duress alert
arrives. Uses no Telstra network signals. Fair to the baseline: it gets duress too, and the
MDT's backup carrier keeps its heartbeat alive.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .simulator import World


@dataclass
class TimerBaseline:
    threshold: timedelta = timedelta(minutes=30)

    def escalated(self, world: World, crew_id: str, now: datetime) -> bool:
        # The existing system only gets duress the existing way: queued on the device it was pressed
        # on until that device has signal. Relay and satellite are Lifeline Link additions.
        if world.duress_delivered(crew_id, now, direct_only=True) is not None:
            return True
        crew = world.crews[crew_id]
        hb = world.last_heartbeat(crew.mdt, now)
        last = hb[0] if hb else None
        called = world.called_in.get(crew_id)          # a crew's "we're OK" call resets the existing timer too
        if called is not None and called <= now and (last is None or called > last):
            last = called
        return last is None or now - last >= self.threshold
