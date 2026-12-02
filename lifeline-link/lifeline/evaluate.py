"""Run incidents through the classifier and the timer baseline, and score both against ground truth.

    python -m lifeline.evaluate --runs 500 --seed 42

Every number this prints is a SIMULATED result: say so wherever it's shown.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .baseline import TimerBaseline
from .classifier import Assessment, ClassifierConfig, Verdict, classify
from .simulator import (SHOULD_ESCALATE, TRUTHS, EvidenceCollector, Incident, Toggles, random_incident, reset_ids)

TICK = timedelta(seconds=30)
CHECK_AFTER = timedelta(minutes=3)    # when the "early verdict" is scored

# What a correct early verdict looks like for each true cause. DURESS_IN_GAP is honestly
# indistinguishable from a dead zone until the queued duress arrives.
EXPECTED = {
    "DEAD_ZONE": {Verdict.EXPECTED_QUIET},
    "INDOOR": {Verdict.EXPECTED_QUIET},
    "NETWORK_OUTAGE": {Verdict.NETWORK_EVENT},
    "DEVICE_FAULT": {Verdict.DEVICE_OR_BEARER},
    "CARRIER_FAILOVER": {Verdict.DEVICE_OR_BEARER, Verdict.OK},
    "INCIDENT": {Verdict.NEEDS_ATTENTION},
    # A duress in a blackspot looks like a normal gap until the alert gets out (relay/satellite can make that early).
    "DURESS_IN_GAP": {Verdict.EXPECTED_QUIET, Verdict.URGENT},
    "DURESS_INDOOR": {Verdict.EXPECTED_QUIET, Verdict.URGENT},
    "APP_FAULT": {Verdict.DEVICE_OR_BEARER},
    "GEOFENCE": {Verdict.REVIEW, Verdict.NEEDS_ATTENTION},   # named scenarios only; not in the random runs
}


@dataclass
class IncidentResult:
    incident: Incident
    timeline: list[tuple[datetime, Assessment, bool]] = field(default_factory=list)  # (t, ours, baseline escalated)

    def at(self, t: datetime) -> Assessment:
        best = self.timeline[0][1]
        for when, a, _ in self.timeline:
            if when <= t:
                best = a
        return best

    def first_escalation(self, ours: bool = True) -> datetime | None:
        start = self.incident.silence_start
        for when, a, base in self.timeline:
            if when < start:
                continue
            if (a.escalated if ours else base):
                return when
        return None


def run_incident(inc: Incident, toggles: Toggles | None = None, cfg: ClassifierConfig | None = None,
                 baseline: TimerBaseline | None = None, learn: bool = True,
                 collector: EvidenceCollector | None = None) -> IncidentResult:
    collector = collector or EvidenceCollector(inc.world, toggles, learn)
    baseline = baseline or TimerBaseline()
    res = IncidentResult(inc)
    t = inc.silence_start - timedelta(minutes=2)
    while t <= inc.window_end:
        a = classify(collector.collect(inc.focal, t), cfg)
        res.timeline.append((t, a, baseline.escalated(inc.world, inc.focal, t)))
        t += TICK
    return res


def _pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = min(len(xs) - 1, max(0, round(q * (len(xs) - 1))))
    return xs[k]


def score(results: list[IncidentResult]) -> dict:
    out: dict = {"n": len(results), "by_truth": {}, "ours": {}, "baseline": {}}
    correct = 0
    confusion: dict[str, dict[str, int]] = {}
    for r in results:
        inc = r.incident
        v = r.at(inc.silence_start + CHECK_AFTER).verdict
        confusion.setdefault(inc.truth, {}).setdefault(v.value, 0)
        confusion[inc.truth][v.value] += 1
        correct += v in EXPECTED[inc.truth]
    out["early_accuracy"] = correct / len(results) if results else None
    out["early_review_rate"] = (sum(r.at(r.incident.silence_start + CHECK_AFTER).needs_human_review for r in results)
                                / len(results)) if results else None
    out["confusion"] = confusion
    # Calibration: is a "high confidence" verdict right more often than a "medium" or "low" one?
    cal = {b: {"n": 0, "correct": 0} for b in ("high", "medium", "low")}
    for r in results:
        a = r.at(r.incident.silence_start + CHECK_AFTER)
        b = "high" if a.confidence >= 0.8 else "medium" if a.confidence >= 0.6 else "low"
        cal[b]["n"] += 1
        cal[b]["correct"] += a.verdict in EXPECTED[r.incident.truth]
    out["calibration"] = cal

    for who, ours in (("ours", True), ("baseline", False)):
        non = [r for r in results if r.incident.truth not in SHOULD_ESCALATE]
        esc = [r for r in results if r.incident.truth in SHOULD_ESCALATE]
        false_esc = sum(1 for r in non if r.first_escalation(ours) is not None)
        tte, missed = [], 0
        for r in esc:
            first = r.first_escalation(ours)
            ref = r.incident.duress_pressed_at or r.incident.silence_start
            if first is None:
                missed += 1
            else:
                tte.append(max(0.0, (first - ref).total_seconds() / 60))
        out[who] = {
            "false_escalations_per_100_non_emergency": round(100 * false_esc / len(non), 1) if non else None,
            "missed_emergencies": missed,
            "emergencies": len(esc),
            "time_to_escalate_min_median": _pct(tte, 0.5),
            "time_to_escalate_min_p90": _pct(tte, 0.9),
        }
    for t in TRUTHS:
        rs = [r for r in results if r.incident.truth == t]
        if rs:
            out["by_truth"][t] = {
                "n": len(rs),
                "early_correct": sum(r.at(r.incident.silence_start + CHECK_AFTER).verdict in EXPECTED[t] for r in rs),
                "ours_escalated": sum(r.first_escalation(True) is not None for r in rs),
                "baseline_escalated": sum(r.first_escalation(False) is not None for r in rs),
            }
    return out


def duress_times(results: list[IncidentResult], ours: bool = True) -> list[float]:
    out = []
    for r in results:
        p = r.incident.duress_pressed_at
        if p is None:
            continue
        first = r.first_escalation(ours)
        if first is not None:
            out.append(max(0.0, (first - p).total_seconds() / 60))
    return out


def evaluate(runs: int, seed: int, toggles: Toggles | None = None, cfg: ClassifierConfig | None = None,
             relay: bool = True, satellite: bool = True, learn: bool = True, timer_min: float = 30,
             assumptions: dict | None = None, sat_delay_min: float | None = None) -> dict:
    reset_ids()
    rng = random.Random(seed)
    incidents = [random_incident(rng, assumptions) for _ in range(runs)]
    for i in incidents:
        i.world.relay_enabled, i.world.satellite_enabled = relay, satellite
        if sat_delay_min is not None:
            i.world.sat_delay = timedelta(minutes=sat_delay_min)
    base = TimerBaseline(timedelta(minutes=timer_min))
    results = [run_incident(i, toggles, cfg, baseline=base, learn=learn) for i in incidents]
    out = score(results)
    ours, base = duress_times(results, True), duress_times(results, False)
    out["duress"] = {"n": len(ours), "ours_median": _pct(ours, 0.5), "ours_p90": _pct(ours, 0.9),
                     "base_median": _pct(base, 0.5), "base_p90": _pct(base, 0.9)}
    return out


def _fmt(x) -> str:
    if x is None:
        return "—"
    return f"{x:.1f}" if isinstance(x, float) else str(x)


def _eval_kw(kw: dict) -> dict:
    return evaluate(**kw)


def run_many(tasks: dict[str, dict], workers: int | None = None) -> dict[str, dict]:
    """Run several evaluate() configurations in parallel processes."""
    from concurrent.futures import ProcessPoolExecutor
    import os
    names = list(tasks)
    with ProcessPoolExecutor(max_workers=workers or os.cpu_count() or 1) as ex:
        return dict(zip(names, ex.map(_eval_kw, [tasks[n] for n in names])))


APIS = ("availability", "loss_of_connectivity", "location_retrieval", "location_verification")


def report(runs: int, seed: int) -> dict:
    C, k = ClassifierConfig, {"runs": runs, "seed": seed}
    tasks = {"full": k}
    tasks.update({f"abl:{api}": {**k, "toggles": Toggles.without(api)} for api in APIS})
    tasks.update({f"var:{n}": {**k, **v} for n, v in {
        "no_relay": {"relay": False},
        "no_satellite": {"satellite": False},
        "queue_only": {"relay": False, "satellite": False},
        "fixed_deadline": {"cfg": C(use_exit_eta=False)},
        "fixed_margin": {"cfg": C(exit_buffer_frac=0.0)},
        "fixed_indoor": {"cfg": C(use_job_windows=False)},
        "no_learning": {"learn": False},
        "no_signal_fade": {"cfg": C(use_signal_fade=False)},
        "any_outage_explains": {"cfg": C(outage_needs_all_tech=False)},
        "previous_version": {"learn": False, "cfg": C(use_signal_fade=False, use_job_windows=False,
                                                      exit_buffer_frac=0.0, moving_hold=timedelta(0),
                                                      outage_needs_all_tech=False)},
        "no_loc_no_fallback": {"toggles": Toggles.without("loss_of_connectivity"), "cfg": C(use_heartbeat_peers=False)},
        "no_lr_no_fallback": {"toggles": Toggles.without("location_retrieval"), "cfg": C(use_app_fallback=False)},
    }.items()})
    done = run_many(tasks)
    full = done["full"]
    ablations = {api: done[f"abl:{api}"] for api in APIS}
    variants = {n[4:]: r for n, r in done.items() if n.startswith("var:")}
    o, b = full["ours"], full["baseline"]
    lines = [
        f"# Lifeline Link — simulated evaluation (runs={runs}, seed={seed})",
        "",
        "All figures are from the simulator with synthetic crews. They are not field results.",
        "",
        "| Metric | Lifeline Link | 30-min check-in timer |",
        "|---|---|---|",
        f"| False escalations per 100 non-emergency silences | {_fmt(o['false_escalations_per_100_non_emergency'])} | {_fmt(b['false_escalations_per_100_non_emergency'])} |",
        f"| Emergencies missed in window | {o['missed_emergencies']} / {o['emergencies']} | {b['missed_emergencies']} / {b['emergencies']} |",
        f"| Time to escalate, median (min) | {_fmt(o['time_to_escalate_min_median'])} | {_fmt(b['time_to_escalate_min_median'])} |",
        f"| Time to escalate, p90 (min) | {_fmt(o['time_to_escalate_min_p90'])} | {_fmt(b['time_to_escalate_min_p90'])} |",
        f"| Correct cause 3 min after silence | {full['early_accuracy']:.0%} | n/a (no cause) |",
        f"| Cases flagged for human review at +3 min (low confidence) | {full['early_review_rate']:.0%} | n/a |",
        "",
        "## By true cause",
        "",
        "| True cause | n | Correct at +3 min | Ours escalated | Baseline escalated |",
        "|---|---|---|---|---|",
    ]
    for t, d in full["by_truth"].items():
        lines.append(f"| {t} | {d['n']} | {d['early_correct']} | {d['ours_escalated']} | {d['baseline_escalated']} |")
    lines += ["", "## Ablation: each Telstra API switched off", "",
              "| Without | Correct at +3 min | Human review at +3 min | False esc. /100 | Missed | Median time to escalate |",
              "|---|---|---|---|---|---|",
              f"| (all four on) | {full['early_accuracy']:.0%} | {full['early_review_rate']:.0%} | {_fmt(o['false_escalations_per_100_non_emergency'])} | "
              f"{o['missed_emergencies']} | {_fmt(o['time_to_escalate_min_median'])} |"]
    for api, a in ablations.items():
        ao = a["ours"]
        lines.append(f"| {api} | {a['early_accuracy']:.0%} | {a['early_review_rate']:.0%} | {_fmt(ao['false_escalations_per_100_non_emergency'])} | "
                     f"{ao['missed_emergencies']} | {_fmt(ao['time_to_escalate_min_median'])} |")
    d = full["duress"]
    lines += ["", "## Duress in a blackspot or indoors: what each improvement adds", "",
              f"Time from the duress press to escalation, over {d['n']} duress incidents. The check-in timer only gets "
              "duress the existing ways: the radio emergency button over GWN, or queued on the device it was pressed on.", "",
              "| Design | Median (min) | Slowest 10% (min) | False alarms /100 (all incidents) |",
              "|---|---|---|---|",
              f"| Lifeline Link, all improvements | {_fmt(d['ours_median'])} | {_fmt(d['ours_p90'])} | "
              f"{_fmt(o['false_escalations_per_100_non_emergency'])} |"]
    names = {"no_relay": "Without phone-to-MDT relay", "no_satellite": "Without satellite text",
             "queue_only": "Queue only (no relay, no satellite)", "fixed_deadline": "Fixed gap length instead of exit time",
             "fixed_margin": "Exit time with a fixed 3-min margin (previous version)",
             "fixed_indoor": "Fixed 15-min indoor window (previous version)",
             "no_learning": "No learned gaps (previous version)",
             "no_signal_fade": "No phone signal-log check",
             "any_outage_explains": "Any listed outage explains a silence (previous rule)",
             "previous_version": "All later false-alarm fixes switched off",
             "no_loc_no_fallback": "Without Loss of Connectivity and no heartbeat fallback",
             "no_lr_no_fallback": "Without Location Retrieval and no frozen-app fallback"}
    for k, v in variants.items():
        lines.append(f"| {names[k]} | {_fmt(v['duress']['ours_median'])} | {_fmt(v['duress']['ours_p90'])} | "
                     f"{_fmt(v['ours']['false_escalations_per_100_non_emergency'])} |")
    lines.append(f"| 30-min check-in timer | {_fmt(d['base_median'])} | {_fmt(d['base_p90'])} | "
                 f"{_fmt(b['false_escalations_per_100_non_emergency'])} |")
    lines += ["", "## Do the confidence levels mean anything?", "",
              "Verdicts 3 minutes after the silence starts, grouped by the confidence shown to the dispatcher.", "",
              "| Confidence | Verdicts | Correct cause |", "|---|---|---|"]
    for b, d in full["calibration"].items():
        lines.append(f"| {b} | {d['n']} | " + (f"{d['correct'] / d['n']:.0%}" if d["n"] else "—") + " |")
    ao = variants["any_outage_explains"]["ours"]
    lines += ["", "## Single-technology outages", "",
              f"With the previous rule (any listed outage explains a silence), the slowest 10% of emergencies took "
              f"{_fmt(ao['time_to_escalate_min_p90'])} min to escalate; requiring the outage to cover every technology "
              f"the devices can use brings that to {_fmt(o['time_to_escalate_min_p90'])} min."]
    text = "\n".join(lines)
    print(text)
    return {"full": full, "ablations": ablations, "variants": variants, "markdown": text}


KEY_METRICS = [
    ("Correct cause at +3 min", lambda r: r["full"]["early_accuracy"], "pct"),
    ("False alarms /100 non-emergency, Lifeline Link", lambda r: r["full"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 non-emergency, 30-min check-in", lambda r: r["full"]["baseline"]["false_escalations_per_100_non_emergency"], "num"),
    ("Median time to escalate (min), Lifeline Link", lambda r: r["full"]["ours"]["time_to_escalate_min_median"], "num"),
    ("Median time to escalate (min), 30-min check-in", lambda r: r["full"]["baseline"]["time_to_escalate_min_median"], "num"),
    ("Emergencies missed, Lifeline Link", lambda r: r["full"]["ours"]["missed_emergencies"], "int"),
    ("Duress press to escalation, median (min), Lifeline Link", lambda r: r["full"]["duress"]["ours_median"], "num"),
    ("Duress press to escalation, median (min), 30-min check-in", lambda r: r["full"]["duress"]["base_median"], "num"),
    ("False alarms /100 without Loss of Connectivity", lambda r: r["ablations"]["loss_of_connectivity"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 without Network Availability", lambda r: r["ablations"]["availability"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 without Location Retrieval", lambda r: r["ablations"]["location_retrieval"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("Human review at +3 min without Location Verification", lambda r: r["ablations"]["location_verification"]["early_review_rate"], "pct"),
    ("False alarms /100 with fixed 3-min exit margin", lambda r: r["variants"]["fixed_margin"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 with fixed 15-min indoor window", lambda r: r["variants"]["fixed_indoor"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 without learned gaps", lambda r: r["variants"]["no_learning"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 without the phone signal-log check", lambda r: r["variants"]["no_signal_fade"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 with all later false-alarm fixes off", lambda r: r["variants"]["previous_version"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("Emergencies: slowest 10% to escalate (min), any listed outage explains a silence", lambda r: r["variants"]["any_outage_explains"]["ours"]["time_to_escalate_min_p90"], "num"),
    ("False alarms /100 without LoC and no fallback", lambda r: r["variants"]["no_loc_no_fallback"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("False alarms /100 without Location Retrieval and no fallback", lambda r: r["variants"]["no_lr_no_fallback"]["ours"]["false_escalations_per_100_non_emergency"], "num"),
    ("Emergencies: slowest 10% to escalate (min), Lifeline Link", lambda r: r["full"]["ours"]["time_to_escalate_min_p90"], "num"),
    ("Emergencies: slowest 10% to escalate (min), fixed 15-min indoor window", lambda r: r["variants"]["fixed_indoor"]["ours"]["time_to_escalate_min_p90"], "num"),
]


def multi_seed(per_seed: dict[int, dict]) -> tuple[list[dict], str]:
    rows, lines = [], []
    seeds = sorted(per_seed)
    lines += [f"# Lifeline Link — results across seeds {', '.join(map(str, seeds))}", "",
              "Each seed is a different random set of incidents. Mean, with the lowest and highest seed in brackets. "
              "All figures are simulated.", "",
              "| Metric | Mean (min–max) | " + " | ".join(f"Seed {s}" for s in seeds) + " |",
              "|---|---|" + "---|" * len(seeds)]
    for name, get, kind in KEY_METRICS:
        vals = [get(per_seed[s]) for s in seeds]
        nums = [v for v in vals if v is not None]
        mean = sum(nums) / len(nums) if nums else None
        f = (lambda v: "—" if v is None else f"{v:.0%}") if kind == "pct" else \
            (lambda v: "—" if v is None else (str(int(v)) if kind == "int" else f"{v:.1f}"))
        rows.append({"metric": name, "kind": kind, "mean": mean, "min": min(nums) if nums else None,
                     "max": max(nums) if nums else None, "values": dict(zip(map(str, seeds), vals))})
        rng = f"{f(mean)} ({f(min(nums))}–{f(max(nums))})" if nums else "—"
        lines.append(f"| {name} | {rng} | " + " | ".join(f(v) for v in vals) + " |")
    return rows, "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44])
    ap.add_argument("--out", type=Path, default=Path("results"))
    ap.add_argument("--combine-only", action="store_true", help="only rebuild the cross-seed summary from saved runs")
    args = ap.parse_args()
    args.out.mkdir(exist_ok=True)
    per_seed = {}
    for seed in args.seeds:
        path = args.out / f"eval_seed{seed}_n{args.runs}.json"
        if args.combine_only:
            per_seed[seed] = json.loads(path.read_text())
            continue
        res = report(args.runs, seed)
        per_seed[seed] = {k: v for k, v in res.items() if k != "markdown"}
        path.write_text(json.dumps(per_seed[seed], indent=2, default=str))
        (args.out / f"eval_seed{seed}_n{args.runs}.md").write_text(res["markdown"] + "\n")
    if len(args.seeds) > 1:
        rows, md = multi_seed(per_seed)
        cal = {b: {"n": sum(per_seed[s]["full"]["calibration"][b]["n"] for s in args.seeds),
                   "correct": sum(per_seed[s]["full"]["calibration"][b]["correct"] for s in args.seeds)}
               for b in ("high", "medium", "low")}
        md += ("\n\n## Do the confidence levels mean anything? (all seeds pooled)\n\n| Confidence | Verdicts | Correct cause |\n|---|---|---|\n"
               + "\n".join(f"| {b} | {d['n']} | " + (f"{d['correct'] / d['n']:.0%}" if d["n"] else "—") + " |"
                           for b, d in cal.items()))
        print("\n" + md)
        (args.out / f"eval_seeds_n{args.runs}.json").write_text(
            json.dumps({"seeds": args.seeds, "rows": rows, "calibration": cal}, indent=2))
        (args.out / f"eval_seeds_n{args.runs}.md").write_text(md + "\n")


if __name__ == "__main__":
    main()
