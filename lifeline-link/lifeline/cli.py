"""Replay a named demo scenario and print what the dispatcher would see.

    python -m lifeline.cli list
    python -m lifeline.cli run known_blackspot
    python -m lifeline.cli run duress_in_dead_zone --all-ticks
    python -m lifeline.cli agent unexplained_silence
"""
from __future__ import annotations

import argparse

from .classifier import LABEL
from .evaluate import run_incident
from .simulator import SCENARIOS, scenario
from .timeutil import local


def run(name: str, all_ticks: bool = False, http: bool = False) -> None:
    inc = scenario(name)
    server = None
    if http:
        # Same run, but every Telstra API call goes over real HTTP to the local mock server,
        # which answers from this scenario's timeline. Only the transport's base URL differs.
        from .adapters.base import LiveTransport
        from .mockserver import MockServer
        from .models import Source
        from .simulator import EvidenceCollector
        holder = {}
        now = lambda: holder["c"].now if "c" in holder else inc.silence_start   # clock exists once the collector does
        server = MockServer(lambda req: inc.world.handle(req, now()), port=0).start()
        holder["c"] = EvidenceCollector(inc.world, transport=LiveTransport(
            token="mock-token", base_url=server.base_url, source=Source.MOCK_SERVER))
        res = run_incident(inc, collector=holder["c"])
    else:
        res = run_incident(inc)
    print(f"\n=== {name}  (true cause: {inc.truth}) ===")
    print(inc.description)
    print(f"Silence starts {local(inc.silence_start)} Brisbane time. All data simulated.\n")
    last = None
    base_flag = False
    for t, a, base in res.timeline:
        changed = (a.verdict, a.escalated) != last or (base and not base_flag)
        if changed or all_ticks:
            mins = (t - inc.silence_start).total_seconds() / 60
            print(f"[{local(t)}  {mins:+5.1f} min]  {a.summary()}")
            for r in a.reasons:
                print(f"      · {r}")
            for s in a.system_alerts:
                print(f"      ! {s}")
            if base and not base_flag:
                print("      (timer baseline escalates here)")
        last = (a.verdict, a.escalated)
        base_flag = base_flag or base
    ours = res.first_escalation(True)
    theirs = res.first_escalation(False)
    print(f"\nLifeline Link escalated: {local(ours) if ours else 'no'} | Timer baseline escalated: "
          f"{local(theirs) if theirs else 'no'}")
    if server is not None:
        ok = sum(1 for _, _, st in server.calls if st < 500)
        print(f"{len(server.calls)} HTTP calls to the mock server at {server.base_url} ({ok} answered).")
        server.stop()


def agent(name: str, minutes: float = 3.0) -> None:
    """Print the bounded agent's investigation of one scenario, `minutes` after the silence starts."""
    from datetime import timedelta

    from .agent import investigate
    from .classifier import classify
    from .simulator import EvidenceCollector, SimToolbox
    inc = scenario(name)
    col = EvidenceCollector(inc.world)
    ev = col.collect(inc.focal, inc.silence_start + timedelta(minutes=minutes))
    a = classify(ev)
    rep = investigate(ev, a, SimToolbox(col, inc.focal))
    print(f"\n=== {name}  {minutes:+.1f} min  (true cause: {inc.truth}) ===")
    print(f"Rules verdict (the agent cannot change it): {a.summary()}")
    print(f"\nInvestigation: {len(rep.steps)} read-only check(s), planner: {rep.planner}")
    for i, st in enumerate(rep.steps, 1):
        print(f"  {i}. {st.tool}\n       why: {st.why}\n       result: {st.result}")
    print("\nProposed actions:")
    for p in rep.proposals:
        print(f"  - {p.action}  [{'needs dispatcher approval' if p.requires_approval else 'no approval needed'}]")
    if not rep.proposals:
        print("  (none)")
    print(f"\nDrafted note ({rep.drafted_by}): {rep.message or '(none)'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    r = sub.add_parser("run")
    r.add_argument("name", choices=sorted(SCENARIOS))
    r.add_argument("--all-ticks", action="store_true")
    r.add_argument("--http", action="store_true", help="make every API call over HTTP to the local mock server")
    g = sub.add_parser("agent", help="show the bounded agent's checks, proposals and drafted note")
    g.add_argument("name", choices=sorted(SCENARIOS))
    g.add_argument("--minutes", type=float, default=3.0, help="minutes after the silence starts (default 3)")
    args = ap.parse_args()
    if args.cmd == "list":
        for n, (truth, _) in SCENARIOS.items():
            print(f"{n:24s} {truth}")
    elif args.cmd == "agent":
        agent(args.name, args.minutes)
    else:
        run(args.name, args.all_ticks, args.http)


if __name__ == "__main__":
    main()
