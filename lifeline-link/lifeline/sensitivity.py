"""Sensitivity check: do the conclusions survive if our assumptions are wrong?

    python3 -m lifeline.sensitivity --runs 300 --seeds 42 43 44

Varies one assumption at a time and re-runs the same random incidents:
- the service's check-in timer (20 / 30 / 45 min)
- the share of blackspots whose signal fades in before the drop (60 / 80 / 95 %)
- satellite text delivery delay (1 / 3 / 6 min)
- real on-scene times 25 % shorter or longer than the classifier assumes
All figures are simulated.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .evaluate import run_many

VARIATIONS = [
    ("Baseline assumptions", "30-min timer, 80% fade in, 3-min satellite, on-scene as assumed", {}),
    ("Check-in timer", "20 min", {"timer_min": 20}),
    ("Check-in timer", "45 min", {"timer_min": 45}),
    ("Blackspots that fade in", "60%", {"assumptions": {"fade_share": 0.6}}),
    ("Blackspots that fade in", "95%", {"assumptions": {"fade_share": 0.95}}),
    ("Satellite text delay", "1 min", {"sat_delay_min": 1}),
    ("Satellite text delay", "6 min", {"sat_delay_min": 6}),
    ("Real on-scene times", "25% shorter", {"assumptions": {"scene_factor": 0.75}}),
    ("Real on-scene times", "25% longer", {"assumptions": {"scene_factor": 1.25}}),
]


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def run(runs: int, seeds: list[int]) -> dict:
    # Results are cached per seed so an interrupted run resumes where it stopped.
    cache_path = Path("results") / f".sensitivity_cache_n{runs}.json"
    done = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    for s in seeds:
        tasks = {f"{i}:{s}": {"runs": runs, "seed": s, **kw} for i, (_, _, kw) in enumerate(VARIATIONS)
                 if f"{i}:{s}" not in done}
        if tasks:
            done.update(run_many(tasks))
            cache_path.parent.mkdir(exist_ok=True)
            cache_path.write_text(json.dumps(done))
    rows = []
    for i, (group, setting, _) in enumerate(VARIATIONS):
        rs = [done[f"{i}:{s}"] for s in seeds]
        row = {
            "group": group, "setting": setting,
            "fa_ours": _mean([r["ours"]["false_escalations_per_100_non_emergency"] for r in rs]),
            "fa_timer": _mean([r["baseline"]["false_escalations_per_100_non_emergency"] for r in rs]),
            "tte_ours": _mean([r["ours"]["time_to_escalate_min_median"] for r in rs]),
            "tte_timer": _mean([r["baseline"]["time_to_escalate_min_median"] for r in rs]),
            "p90_ours": _mean([r["ours"]["time_to_escalate_min_p90"] for r in rs]),
            "p90_timer": _mean([r["baseline"]["time_to_escalate_min_p90"] for r in rs]),
            "missed_ours": sum(r["ours"]["missed_emergencies"] for r in rs),
            "missed_timer": sum(r["baseline"]["missed_emergencies"] for r in rs),
        }
        row["ahead"] = bool(row["fa_ours"] < row["fa_timer"] and row["tte_ours"] <= row["tte_timer"]
                            and row["missed_ours"] <= row["missed_timer"])
        rows.append(row)
    return {"runs": runs, "seeds": seeds, "rows": rows}


def markdown(res: dict) -> str:
    f = lambda v: "—" if v is None else f"{v:.1f}"
    lines = [f"# Sensitivity check ({res['runs']} incidents x seeds {', '.join(map(str, res['seeds']))}, mean)", "",
             "One assumption changed at a time. All figures are simulated.", "",
             "| Assumption | Setting | False alarms /100: ours | timer | Median min to escalate: ours | timer | "
             "Slowest 10%: ours | timer | Ahead on false alarms and speed? |", "|---|---|---|---|---|---|---|---|---|"]
    for r in res["rows"]:
        lines.append(f"| {r['group']} | {r['setting']} | {f(r['fa_ours'])} | {f(r['fa_timer'])} | {f(r['tte_ours'])} | "
                     f"{f(r['tte_timer'])} | {f(r['p90_ours'])} | {f(r['p90_timer'])} | {'yes' if r['ahead'] else 'NO'} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44])
    ap.add_argument("--out", type=Path, default=Path("results"))
    args = ap.parse_args()
    res = run(args.runs, args.seeds)
    md = markdown(res)
    print(md)
    args.out.mkdir(exist_ok=True)
    (args.out / f"sensitivity_n{args.runs}.json").write_text(json.dumps(res, indent=2))
    (args.out / f"sensitivity_n{args.runs}.md").write_text(md + "\n")


if __name__ == "__main__":
    main()
