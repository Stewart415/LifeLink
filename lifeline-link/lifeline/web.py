"""Export simulator runs for the web console.

    python -m lifeline.web            # writes web/data.json and web/data.js

For every named scenario, with all four APIs on and with each API switched off, this records,
at every tick and for EVERY crew on the map:
- the classifier's assessment with no radio check, after a radio check was answered, and after
  one went unanswered (the dispatcher's radio-check buttons pick between these),
- whether the service's 30-minute check-in timer has escalated,
and, for the incident crew, the signals behind the verdict. Assessments are de-duplicated into a
table. The page only replays this file, so it always shows exactly what the Python code decided.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import timedelta
from pathlib import Path

from .agent import investigate
from .coverage import learn_gaps
from .baseline import TimerBaseline
from .prep import JOB_PACKS, PreGapWarning
from . import geo
from .classifier import ACTION, LABEL, ClassifierConfig, Verdict, best_position, classify
from .evaluate import TICK
from .simulator import (GWN_DELAY, PENRITH_CENTRE, SAT_DELAY, SCENARIOS, SCENE_RADIUS_M, EvidenceCollector,
                        SimToolbox, Toggles, scenario)
from .timeutil import local

ROOT = Path(__file__).resolve().parents[1]
APIS = ["availability", "loss_of_connectivity", "location_retrieval", "location_verification"]
VERDICTS = [v.value for v in Verdict]


class Table:
    def __init__(self):
        self.rows: list = []
        self.index: dict[str, int] = {}

    def __call__(self, row) -> int:
        key = json.dumps(row, separators=(",", ":"))
        if key not in self.index:
            self.index[key] = len(self.rows)
            self.rows.append(row)
        return self.index[key]


def _age(now, t):
    return None if t is None else int((now - t).total_seconds())


def signals(ev, toggles: Toggles, on_scene: bool) -> dict:
    now = ev.now
    sig: dict = {
        "mdt": {"bearer": ev.mdt_last_bearer if ev.mdt_last_hb and _age(now, ev.mdt_last_hb) <= 90 else None,
                "age": _age(now, ev.mdt_last_hb)},
        "phone": None if not ev.has_phone else {"age": _age(now, ev.phone_last_hb)},
        "gap": None if ev.known_gap is None else {
            "id": ev.known_gap.gap_id, "exp": int(ev.known_gap.expected_duration.total_seconds() // 60),
            "ack": ev.gap_acknowledged, "learned": ev.known_gap.learned_from},
        "duress": None if ev.duress is None else {"p": local(ev.duress.pressed_at), "d": local(ev.duress.delivered_at),
                                                  "path": ev.duress.path, "dev": ev.duress.device},
        "exit": local(ev.gap_exit_eta, "%H:%M") if ev.gap_exit_eta and ev.known_gap else None,
        "gps": None if ev.last_gps is None else {"lat": round(ev.last_gps.pos.lat, 6), "lon": round(ev.last_gps.pos.lon, 6),
                                                 "age": _age(now, ev.last_gps.at), "acc": int(ev.last_gps.accuracy_m),
                                                 "dev": ev.last_gps.device},
        "best": best_position(ev)[0],
        "fence": None if ev.scene is None or not on_scene else {
            "veh": None if ev.mdt_gps is None else [round(ev.mdt_gps.pos.lat, 6), round(ev.mdt_gps.pos.lon, 6),
                                                    int(geo.haversine_m(ev.mdt_gps.pos, ev.scene))],
            "ph": None if ev.phone_gps is None else [round(ev.phone_gps.pos.lat, 6), round(ev.phone_gps.pos.lon, 6),
                                                     int(geo.haversine_m(ev.phone_gps.pos, ev.scene))],
            "kmh": int(ev.vehicle_speed_kmh or 0), "r": int(ClassifierConfig().scene_fence_m)},
    }
    sig["loc"] = "off" if not toggles.loss_of_connectivity else {
        "mdt": local(ev.mdt_telstra_lost_at) if ev.mdt_telstra_lost_at else None,
        "phone": local(ev.phone_telstra_lost_at) if ev.phone_telstra_lost_at else None,
        "peers": ev.peer_losses or 0}
    av = ev.availability
    sig["av"] = "off" if not toggles.availability else {
        "status": av.status.value,
        "out": [{"tech": o.technology, "planned": o.is_planned, "bucket": o.bucket,
                 "start": local(o.start, "%H:%M"), "end": local(o.end, "%H:%M")} for o in av.outages][:3]}
    lr = ev.location
    sig["lr"] = "off" if not toggles.location_retrieval else (
        {"ok": True, "age": int(lr.age_s or 0), "r": int(lr.area.worst_case_radius_m),
         "lat": round(lr.area.centroid.lat, 6), "lon": round(lr.area.centroid.lon, 6)} if lr.available
        else {"ok": False, "code": lr.error.code if lr.error else "UNKNOWN"})
    lv = ev.verification
    if not toggles.location_verification:
        sig["lv"] = "off"
    elif lv is None:
        sig["lv"] = "na"
    else:
        sig["lv"] = {"v": lv.verdict.value, "m": lv.match_rate, "code": lv.error.code if lv.error else None}
    return sig


def phone_state(inc, t) -> dict:
    """What the incident crew's phone app shows at time t (simulated crew app)."""
    w, crew = inc.world, inc.world.crews[inc.focal]
    ph, s = crew.phone, inc.silence_start
    cid = crew.crew_id
    if ph is None:
        return {"k": "none", "title": "No crew phone", "lines": ["This crew only has the vehicle MDT."], "pack": None}
    pack = JOB_PACKS.get(crew.job_type, JOB_PACKS["general"])
    online = ph.bearer_at(t) is not None
    gap = w.known_gaps[0] if w.known_gaps else None
    down = next((i for i in ph.telstra_down if i.contains(t)), None)
    past = [i for i in ph.telstra_down if i.end is not None and i.end <= t]
    queue = 0 if down is None else 1 + int((t - down.start).total_seconds() // 240)
    press = w.duress.get(cid)
    if press is not None and press.at <= t:
        sig = w.duress_delivered(cid, t)
        lines = [f"Pressed {local(press.at)}"]
        phone_had_signal = ph.bearer_at(press.at) is not None
        lines.append("Mobile data: sent" if phone_had_signal else "Mobile data: no signal")
        if not phone_had_signal:
            if crew.job_stage == "on_scene":
                lines.append("Vehicle MDT link: " + ("sent" if (sig and sig.path == "relay") else
                             "connected, sending" if w.phone_near_mdt.get(cid) else "blocked by walls"))
            sky = w.sky.get(cid, "none")
            if sky == "open":
                lines.append("Satellite text: " + (f"sent {local(press.at + SAT_DELAY)}" if t >= press.at + SAT_DELAY else "sending, needs open sky"))
            elif sky == "covered":
                lines.append("Satellite text: no view of the sky")
            else:
                lines.append("Satellite text: not supported on this phone")
        if press.radio:
            lines.append("Radio emergency button: " + ("received over GWN" if w.gwn_ok.get(cid, True) and t >= press.at + GWN_DELAY
                                                        else "sending over GWN" if w.gwn_ok.get(cid, True) else "no GWN signal here"))
        lines.append(f"Received by dispatch {local(sig.delivered_at)}" if sig else
                     "Not yet received by dispatch." + ("" if press.radio else " Use the radio emergency button."))
        return {"k": "duress", "title": "Duress active", "lines": lines, "pack": None}
    if inc.truth == "INCIDENT" and t >= s:
        return {"k": "dead", "title": "Phone unreachable", "lines": [f"No data from this phone since {local(s)}."], "pack": None}
    if online and gap is not None and t < s and inc.truth in ("DEAD_ZONE", "DURESS_IN_GAP"):
        exit_at = w.gap_exit.get(cid)
        warn = PreGapWarning(cid, gap, s - t, pack, None, (exit_at - t) if exit_at else None)
        acked = cid in w.acks and w.acks[cid] <= t
        return {"k": "warn", "title": "Coverage gap ahead", "lines": [warn.message().replace(" Tap to acknowledge.", "")],
                "pack": pack, "ack": acked, "exit": local(exit_at, "%H:%M") if exit_at else None}
    if not online:
        if gap is not None and inc.truth in ("DEAD_ZONE", "DURESS_IN_GAP"):
            exit_at = w.gap_exit.get(cid)
            lines = [f"In coverage gap {gap.gap_id}." + (f" Back in coverage about {local(exit_at, '%H:%M')}." if exit_at else "")]
        elif crew.job_stage == "on_scene":
            lines = ["No signal inside the building.",
                     "Vehicle MDT link: " + ("connected" if w.phone_near_mdt.get(cid) else "out of range")]
        else:
            lines = ["Searching for signal."]
        lines.append(f"{queue} paperwork item{'s' if queue != 1 else ''} saved on the phone, will send later")
        return {"k": "nosig", "title": "No mobile signal", "lines": lines, "pack": pack}
    if past and (t - past[-1].end).total_seconds() < 180:
        n = 1 + int((past[-1].end - past[-1].start).total_seconds() // 240)
        return {"k": "ok", "title": "Back in coverage", "lines": [f"{n} saved paperwork items sent."], "pack": None}
    return {"k": "ok", "title": "Connected", "lines": ["Telstra mobile data", "Job pack loaded for this job"], "pack": None}


def run(name: str, toggles: Toggles, S: Table, A: Table, G: Table, P: Table) -> dict:
    inc = scenario(name)
    world = inc.world
    col = EvidenceCollector(world, toggles)
    base = TimerBaseline()
    focal = world.crews[inc.focal]

    def enc(a) -> int:
        return A([VERDICTS.index(a.verdict.value), a.confidence, local(a.deadline, "%H:%M") if a.deadline else 0,
                  [S(x) for x in a.reasons], [S(x) for x in a.system_alerts], a.detail or 0])

    def enc_agent(ev, a) -> int:
        r = investigate(ev, a, SimToolbox(col, inc.focal))
        return G([[[S(st.tool), S(st.why), S(st.result)] for st in r.steps],
                  [[S(pr.action), int(pr.requires_approval)] for pr in r.proposals], S(r.message)])

    out = {"t": [], "m": [], "sig": [], "ag": [], "ph": [], "crews": {cid: {"b": "", "a": []} for cid in world.crews}}
    first_ours = first_base = None
    t = inc.silence_start - timedelta(minutes=2)
    while t <= inc.window_end:
        out["t"].append(local(t))
        out["m"].append(round((t - inc.silence_start).total_seconds() / 60, 1))
        for cid in world.crews:
            ev = col.collect(cid, t)
            plain = classify(ev)
            answered = classify(dataclasses.replace(ev, radio="answered"))
            unanswered = classify(dataclasses.replace(ev, radio="no_answer"))
            # Variants are "what if the dispatcher enters this now", so scripted call-ins are left out of them.
            ev_called = dataclasses.replace(ev, called_in=True)
            called = classify(ev_called)
            b = base.escalated(world, cid, t)
            out["crews"][cid]["a"].append([enc(plain), enc(answered), enc(unanswered), enc(called)])
            out["crews"][cid]["b"] += "1" if b else "0"
            if cid == inc.focal:
                out["sig"].append(signals(ev, toggles, focal.job_stage == "on_scene"))
                out["ag"].append([enc_agent(ev, plain), enc_agent(dataclasses.replace(ev, radio="answered"), answered),
                                  enc_agent(dataclasses.replace(ev, radio="no_answer"), unanswered),
                                  enc_agent(ev_called, called)])
                out["ph"].append(P(phone_state(inc, t)))
                if t >= inc.silence_start:
                    if plain.escalated and first_ours is None:
                        first_ours = local(t)
                    if b and first_base is None:
                        first_base = local(t)
        t += TICK
    out["firstOurs"], out["firstBase"] = first_ours, first_base
    return out


def geometry(inc) -> dict:
    w = inc.world
    return {
        "centre": [PENRITH_CENTRE.lat, PENRITH_CENTRE.lon],
        "crews": [{"id": c.crew_id, "lat": c.position.lat, "lon": c.position.lon, "stage": c.job_stage,
                   "job": c.job_type, "focal": c.crew_id == inc.focal, "phone": c.phone is not None, "single": c.single_officer} for c in w.crews.values()],
        "gaps": [{"id": g.gap_id, "lat": g.center.lat, "lon": g.center.lon, "r": g.radius_m,
                  "exp": int(g.expected_duration.total_seconds() // 60), "learned": g.learned_from}
                 for g in w.known_gaps + learn_gaps(w.history)],
        "silences": [{"lat": r.pos.lat, "lon": r.pos.lon} for r in w.history],
        # where the incident crew's devices end up, so the map can fit their whole path
        "extent": [[p.lat, p.lon] for _, p in (w.crews[inc.focal].moves + (w.crews[inc.focal].phone_moves or []))],
        "scene": None if w.crews[inc.focal].scene is None else {
            "lat": w.crews[inc.focal].scene.lat, "lon": w.crews[inc.focal].scene.lon, "r": SCENE_RADIUS_M},
    }


def export(out: Path = ROOT / "web" / "data.json") -> Path:
    S, A, G, P = Table(), Table(), Table(), Table()
    scenarios = []
    for name, (truth, _) in SCENARIOS.items():
        inc = scenario(name)
        crew = inc.world.crews[inc.focal]
        runs = {"all": run(name, Toggles(), S, A, G, P)}
        for api in APIS:
            runs[api] = run(name, Toggles.without(api), S, A, G, P)
        scenarios.append({"name": name, "truth": truth, "description": inc.description,
                          "crew": inc.focal, "stage": crew.job_stage, "job": crew.job_type,
                          "suburb": f"{crew.area.suburb} {crew.area.state} {crew.area.postcode}",
                          "silence": local(inc.silence_start),
                          "duress": local(inc.duress_pressed_at) if inc.duress_pressed_at else None,
                          "geo": geometry(inc), "runs": runs})
    ev_path = ROOT / "results" / "eval_seed42_n300.json"
    seeds_path = ROOT / "results" / "eval_seeds_n300.json"
    sens_path = ROOT / "results" / "sensitivity_n300.json"
    data = {"strings": S.rows, "assessments": A.rows, "agents": G.rows, "phones": P.rows, "verdicts": VERDICTS,
            "labels": {v.value: LABEL[v] for v in LABEL}, "actions": {v.value: ACTION[v] for v in ACTION},
            "scenarios": scenarios,
            "evaluation": json.loads(ev_path.read_text()) if ev_path.exists() else None,
            "seeds": json.loads(seeds_path.read_text()) if seeds_path.exists() else None,
            "sensitivity": json.loads(sens_path.read_text()) if sens_path.exists() else None}
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, separators=(",", ":"))
    out.write_text(payload)
    # Same data as a script, so web/index.html also works when opened straight from disk
    # (browsers block fetch() of a local file).
    out.with_suffix(".js").write_text("window.LIFELINE_DATA=" + payload + ";\n")
    return out


if __name__ == "__main__":
    p = export()
    print(f"wrote {p} ({p.stat().st_size // 1024} KB)")
