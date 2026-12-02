from datetime import timedelta

import pytest

from lifeline import geo
from lifeline.classifier import Verdict
from lifeline.errors import parse_errors
from lifeline.evaluate import CHECK_AFTER, run_incident
from lifeline.models import ErrorCategory, KnownGap, LatLon
from lifeline.phone import normalise, to_e164, to_loc
from lifeline.prep import check_upcoming_gap
from lifeline.simulator import Toggles, scenario


def test_phone_formats():
    assert normalise("0412 345 678") == normalise("+61412345678") == "61412345678"
    assert to_e164("0412345678") == "+61412345678" and to_loc("+61412345678") == "61412345678"
    with pytest.raises(ValueError):
        normalise("12345")


def test_error_shapes_and_prefixes():
    flat = parse_errors("x", 422, {"code": "LOCATION_RETRIEVAL.UNABLE_TO_LOCATE", "message": "m", "status": 422})[0]
    plain = parse_errors("x", 422, {"code": "SERVICE_NOT_APPLICABLE", "message": "m"})[0]
    listed = parse_errors("x", 400, {"errors": [{"code": "INVALID_ARGUMENT", "issue": "bad"}]})[0]
    assert flat.code == "UNABLE_TO_LOCATE" and flat.raw_code.startswith("LOCATION_RETRIEVAL.")
    assert plain.category is ErrorCategory.NOT_ELIGIBLE
    assert listed.is_client_bug and listed.message == "bad"
    assert parse_errors("x", 503, "oops")[0].category is ErrorCategory.TRANSIENT


def test_geo_overlap():
    from lifeline.models import LocationArea
    c = LatLon(-33.75, 150.69)
    area = LocationArea("CIRCLE", center=c, radius_m=300)
    assert geo.overlap_fraction(area, c, 1000) == 1.0
    assert geo.overlap_fraction(area, geo.offset(c, 5000, 0), 500) == 0.0
    assert 0.0 < geo.overlap_fraction(area, geo.offset(c, 300, 0), 300) < 1.0


def verdict_at(name, minutes, toggles=None):
    res = run_incident(scenario(name), toggles)
    return res, res.at(res.incident.silence_start + timedelta(minutes=minutes))


@pytest.mark.parametrize("name,expected", [
    ("known_blackspot", Verdict.EXPECTED_QUIET),
    ("unexplained_silence", Verdict.NEEDS_ATTENTION),
    ("area_outage", Verdict.NETWORK_EVENT),
    ("area_outage_unlisted", Verdict.NETWORK_EVENT),   # peers via Loss of Connectivity, before listing
    ("carrier_failover", Verdict.DEVICE_OR_BEARER),
    ("indoor_gap", Verdict.EXPECTED_QUIET),
    ("device_fault", Verdict.DEVICE_OR_BEARER),
])
def test_scenarios_early_verdict(name, expected):
    _, a = verdict_at(name, CHECK_AFTER.total_seconds() / 60)
    assert a.verdict is expected, a.reasons


def test_known_blackspot_never_escalates():
    res = run_incident(scenario("known_blackspot"))
    assert res.first_escalation(ours=True) is None


def test_long_outage_no_crew_alarm_but_check_in_timer_fires():
    res = run_incident(scenario("area_outage"))       # 40-min outage > 30-min check-in
    assert res.first_escalation(ours=True) is None
    assert res.first_escalation(ours=False) is not None


def test_overrun_escalates_after_deadline():
    res = run_incident(scenario("blackspot_overrun"))
    first = res.first_escalation(True)
    assert first is not None
    assert "Expected window ended" in res.at(first).reasons[0]


def test_duress_urgent_on_delivery_with_delay_explained():
    res = run_incident(scenario("duress_in_dead_zone"))
    first = res.first_escalation(True)
    a = res.at(first)
    assert a.verdict is Verdict.URGENT and a.confidence == 1.0
    assert any("Queued while out of coverage" in r for r in a.reasons)


def test_unexplained_silence_beats_timer():
    res = run_incident(scenario("unexplained_silence"))
    ours, base = res.first_escalation(True), res.first_escalation(False)
    assert ours < base
    assert (ours - res.incident.silence_start) <= timedelta(minutes=2)


def test_unlisted_outage_without_loc_falls_back_to_own_data():
    """Without Loss of Connectivity, crews stopping together still reveal the outage, at lower confidence."""
    _, with_loc = verdict_at("area_outage_unlisted", 3)
    _, a = verdict_at("area_outage_unlisted", 3, Toggles.without("loss_of_connectivity"))
    assert a.verdict is Verdict.NETWORK_EVENT
    assert any("our own crew data" in r for r in a.reasons)
    assert a.confidence < with_loc.confidence


def test_heartbeat_fallback_can_be_switched_off():
    from lifeline.classifier import ClassifierConfig, classify
    from lifeline.simulator import EvidenceCollector
    inc = scenario("area_outage_unlisted")
    col = EvidenceCollector(inc.world, Toggles.without("loss_of_connectivity"))
    ev = col.collect(inc.focal, inc.silence_start + timedelta(minutes=3))
    assert classify(ev, ClassifierConfig(use_heartbeat_peers=False)).verdict is Verdict.NEEDS_ATTENTION


def test_client_bug_raises_system_alert_not_crew_verdict():
    from lifeline.simulator import EvidenceCollector
    from lifeline.classifier import classify
    import lifeline.simulator as sim
    inc = scenario("indoor_gap")
    old = sim.SCENE_RADIUS_M
    sim.SCENE_RADIUS_M = 50   # below the simulated minimum -> INVALID_AREA
    try:
        col = EvidenceCollector(inc.world)
        a = classify(col.collect(inc.focal, inc.silence_start + timedelta(minutes=3)))
    finally:
        sim.SCENE_RADIUS_M = old
    assert any("System fault" in s for s in a.system_alerts)
    assert a.verdict is not Verdict.NEEDS_ATTENTION


def test_pre_gap_warning():
    start = LatLon(-33.75, 150.65)
    route = [start, geo.offset(start, 10_000, 0)]
    gap = KnownGap("G1", geo.offset(start, 6_000, 0), 1_000, timedelta(minutes=8))
    w = check_upcoming_gap("AMB-14", route, speed_mps=16.7, gaps=[gap], job_type="fall")
    assert w is not None and 4 <= w.eta.total_seconds() / 60 <= 6
    assert "Falls" in w.pack[0] and "acknowledge" in w.message()
    assert check_upcoming_gap("AMB-14", route, 16.7, [gap], lookahead=timedelta(minutes=2)) is None


# ---------------------------------------------------------------- duress delivery improvements

def _press_to_escalation(name, ours=True):
    res = run_incident(scenario(name))
    first = res.first_escalation(ours)
    return res, (first - res.incident.duress_pressed_at).total_seconds() / 60 if first else None


def test_duress_indoor_relayed_through_mdt_immediately():
    res, mins = _press_to_escalation("duress_indoor_relay")
    assert mins is not None and mins <= 0.5
    assert any("passed the alert to the vehicle MDT" in r for r in res.at(res.first_escalation(True)).reasons)
    _, base_mins = _press_to_escalation("duress_indoor_relay", ours=False)
    assert base_mins is not None and base_mins >= 8          # baseline waits for the phone's own signal


def test_duress_open_sky_goes_by_satellite():
    res, mins = _press_to_escalation("duress_open_sky")
    assert mins is not None and 2.5 <= mins <= 3.5            # SAT_DELAY = 3 min
    assert any("satellite text" in r for r in res.at(res.first_escalation(True)).reasons)


def test_duress_under_trees_waits_honestly():
    res, mins = _press_to_escalation("duress_under_trees")
    assert mins is not None and mins >= 16                    # queued until signal returns
    assert any("Queued while out of coverage" in r for r in res.at(res.first_escalation(True)).reasons)


def test_exit_time_deadline_used_when_route_known():
    _, a = verdict_at("known_blackspot", 3)
    assert any("Expected out of the gap" in r for r in a.reasons)
    # 12 min inside the gap: exit at +12, margin 3 min + 25% of 12 = 6 min -> deadline at +18
    assert (a.deadline - run_incident(scenario("known_blackspot")).incident.silence_start).total_seconds() / 60 == 18


def test_fixed_duration_fallback_without_route():
    _, a = verdict_at("blackspot_overrun", 3)
    assert any("No route on file" in r for r in a.reasons)


def test_pre_gap_warning_gives_exit_time():
    start = LatLon(-33.75, 150.65)
    route = [start, geo.offset(start, 10_000, 0)]
    gap = KnownGap("G1", geo.offset(start, 6_000, 0), 1_000, timedelta(minutes=8))
    w = check_upcoming_gap("AMB-14", route, speed_mps=16.7, gaps=[gap])
    inside_min = (w.exit_eta - w.eta).total_seconds() / 60
    assert 1.8 <= inside_min <= 2.2                           # 2 km at ~60 km/h
    assert "no signal for about 2 min" in w.message()


# ---------------------------------------------------------------- bounded agent

def _agent(name, minutes=3, llm=None, radio=None):
    import dataclasses
    from lifeline.agent import investigate
    from lifeline.classifier import classify
    from lifeline.simulator import EvidenceCollector, SimToolbox
    inc = scenario(name)
    col = EvidenceCollector(inc.world)
    ev = col.collect(inc.focal, inc.silence_start + timedelta(minutes=minutes))
    if radio:
        ev = dataclasses.replace(ev, radio=radio)
    a = classify(ev)
    return a, investigate(ev, a, SimToolbox(col, inc.focal), llm=llm)


def test_agent_investigates_unexplained_silence_and_only_proposes():
    a, rep = _agent("unexplained_silence")
    tools = [s.tool for s in rep.steps]
    assert tools[0].startswith("Location Retrieval · ask for 100 m")
    assert any("accept any accuracy" in t for t in tools)          # tight request failed, fell back
    assert any("nearest reporting unit" in t for t in tools)
    assert len(rep.steps) <= 5
    assert rep.proposals and all(p.requires_approval for p in rep.proposals)
    assert "Radio check" in rep.proposals[0].action
    assert rep.message.startswith("AMB-14: Needs attention")


def test_agent_does_not_change_the_verdict_and_is_quiet_when_ok():
    a, rep = _agent("known_blackspot", minutes=-1)
    assert a.verdict is Verdict.OK and rep.steps == [] and rep.proposals == []


def test_agent_llm_may_only_reorder_allowed_tools():
    _, rep = _agent("unexplained_silence", llm=lambda prompt: "nearest_unit" if "Allowed tools" in prompt else "x")
    assert rep.planner == "llm" and "nearest reporting unit" in rep.steps[0].tool
    assert rep.drafted_by == "template"                           # bad rewrite rejected
    _, rep2 = _agent("unexplained_silence", llm=lambda prompt: "launch_helicopter")
    assert rep2.planner == "rules" and rep2.steps[0].tool.startswith("Location Retrieval")


def test_agent_no_answer_proposes_dispatch():
    a, rep = _agent("known_blackspot", radio="no_answer")
    assert a.verdict is Verdict.NEEDS_ATTENTION and rep.proposals[0].action.startswith("Dispatch AMB-")


def test_sim_honours_max_surface():
    from lifeline.simulator import EvidenceCollector, SimToolbox
    inc = scenario("known_blackspot")
    col = EvidenceCollector(inc.world); col.collect(inc.focal, inc.silence_start)
    tb = SimToolbox(col, inc.focal)
    assert tb.retrieve_location(31_416).error.code == "UNABLE_TO_FULFILL_MAX_SURFACE"
    assert tb.retrieve_location().available


def test_gateway_401_is_auth_not_crew_evidence():
    e = parse_errors("location_retrieval", 401, {"okapi_error": "CLIENT ERROR [401]: Authorisation required"})[0]
    assert e.code == "UNAUTHENTICATED" and e.category is ErrorCategory.AUTH and e.is_client_bug


def test_clean_token_strips_portal_noise(capsys):
    from lifeline.live import clean_token
    tok = "abcDEF1234567890abcdEF12"
    for raw in (tok, f"  {tok}  ", f"Token: {tok}", f"Bearer {tok}", f"'{tok}'", f"Token: {tok}\nExpires in: 59:36"):
        assert clean_token(raw) == tok
    assert tok not in capsys.readouterr().out


# ---------------------------------------------------------------- GPS layering, radio duress, frozen app

def test_frozen_app_explained_by_location_retrieval():
    _, a = verdict_at("mdt_app_frozen", 5)
    assert a.verdict is Verdict.DEVICE_OR_BEARER
    assert any("SIM is still on the network" in r for r in a.reasons)
    assert any("has moved" in r for r in a.reasons)                  # fresher network fix beats stale GPS
    _, off = verdict_at("mdt_app_frozen", 5, Toggles.without("location_retrieval"))
    assert off.verdict is Verdict.REVIEW                                # without it: a human checks instead
    assert any("no SIM loss" in r for r in off.reasons)


def test_radio_duress_gets_out_of_thick_concrete():
    res, mins = _press_to_escalation("duress_thick_concrete")
    assert mins is not None and mins <= 0.5
    a = res.at(res.first_escalation(True))
    assert any("over GWN" in r for r in a.reasons)


def test_basement_falls_back_to_indoor_deadline():
    res = run_incident(scenario("duress_basement"))
    first = res.first_escalation(True)
    a = res.at(first)
    assert a.verdict is Verdict.NEEDS_ATTENTION and "Expected window ended" in a.reasons[0]
    assert (first - res.incident.silence_start).total_seconds() / 60 <= 26     # fall job: 25-min window
    base = res.first_escalation(False)
    assert base is None or base > first


def test_escalation_says_where_to_send_help():
    _, a = verdict_at("unexplained_silence", 3)
    assert a.reasons[-1].startswith("Best position: last GPS fix from the crew phone")


# ---------------------------------------------------------------- job windows and learned gaps

def test_long_cardiac_arrest_job_indoors_does_not_escalate():
    res = run_incident(scenario("long_job_indoors"))
    assert res.first_escalation(True) is None
    from lifeline.classifier import ClassifierConfig
    old = run_incident(scenario("long_job_indoors"), cfg=ClassifierConfig(use_job_windows=False))
    assert old.first_escalation(True) is not None                    # the old 15-min window raised an alarm


def test_learned_gap_turns_alarm_into_expected_quiet():
    _, a = verdict_at("learned_gap", 3)
    assert a.verdict is Verdict.EXPECTED_QUIET and any("learned from 2 earlier crew silences" in r for r in a.reasons)
    _, b = verdict_at("first_time_gap_abrupt", 3)                      # no history, no fade: looks like a crash
    assert b.verdict is Verdict.NEEDS_ATTENTION


def test_learning_needs_two_safe_silences():
    from datetime import datetime, timezone
    from lifeline.coverage import SilenceRecord, learn_gaps
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    p = LatLon(-33.75, 150.69)
    safe = lambda d: SilenceRecord(geo.offset(p, d, 0), t0, t0 + timedelta(minutes=10), geo.offset(p, 1000, 0))
    assert learn_gaps([safe(0)]) == []                                     # one is never enough
    assert len(learn_gaps([safe(0), safe(200)])) == 1
    unsafe = SilenceRecord(p, t0, t0 + timedelta(minutes=10), p, duress=True)
    assert learn_gaps([safe(0), unsafe]) == []                             # duress silences are not learned
    far = SilenceRecord(p, t0, t0 + timedelta(minutes=10), geo.offset(p, 9000, 0))
    assert learn_gaps([safe(0), far]) == []                                # crew didn't reappear nearby


def test_incident_inside_learned_gap_is_caught_by_the_deadline():
    from lifeline.simulator import make_incident
    res = run_incident(make_incident("INCIDENT", {"in_learned_gap": True}))
    first = res.first_escalation(True)
    assert first is not None and "Expected window ended" in res.at(first).reasons[0]
    assert (first - res.incident.silence_start) <= timedelta(minutes=16)


# ---------------------------------------------------------------- MDT signal log, moving vehicle, LR errors

def test_signal_fade_marks_a_new_blackspot_and_abrupt_drop_does_not():
    _, a = verdict_at("first_time_gap", 3)
    assert a.verdict is Verdict.EXPECTED_QUIET and any("crew phone signal log" in r for r in a.reasons)
    from lifeline.classifier import ClassifierConfig
    res = run_incident(scenario("first_time_gap"), cfg=ClassifierConfig(use_signal_fade=False))
    assert res.first_escalation(True) is not None


def test_crash_in_weak_signal_still_escalates_before_the_timer():
    res = run_incident(scenario("crash_in_weak_signal"))
    ours, base = res.first_escalation(True), res.first_escalation(False)
    assert ours is not None and "Expected window ended" in res.at(ours).reasons[0]
    assert ours - res.incident.silence_start <= timedelta(minutes=13) and ours < base


def test_moving_vehicle_extends_frozen_app_deadline():
    from lifeline.simulator import make_incident
    inc = make_incident("APP_FAULT", {"duration_min": 38, "moving": True, "drive_min": 20})
    res = run_incident(inc)
    first = res.first_escalation(True)
    # Without the hold it escalates 30 min after the last report; the vehicle drives until +20,
    # so the hold pushes that to about +35.
    assert first is not None and first - inc.silence_start >= timedelta(minutes=34)
    a = res.at(inc.silence_start + timedelta(minutes=20))        # the hold only shows once it extends the deadline
    assert any("someone is driving it" in r for r in a.reasons)


def test_frozen_app_with_location_error_goes_to_review():
    from lifeline.simulator import make_incident
    inc = make_incident("APP_FAULT", {"duration_min": 20, "stale_location": True})
    a = run_incident(inc).at(inc.silence_start + timedelta(minutes=5))
    assert a.verdict is Verdict.REVIEW and any("no SIM loss" in r for r in a.reasons)


# ---------------------------------------------------------------- outages by technology, calibration, sensitivity

def test_5g_only_outage_does_not_hide_a_crash():
    _, a = verdict_at("crash_during_5g_outage", 3)
    assert a.verdict is Verdict.NEEDS_ATTENTION and any("5G-only outage" in r for r in a.reasons)
    from lifeline.classifier import ClassifierConfig
    old = run_incident(scenario("crash_during_5g_outage"), cfg=ClassifierConfig(outage_needs_all_tech=False))
    assert old.at(old.incident.silence_start + timedelta(minutes=3)).verdict is Verdict.NETWORK_EVENT   # the old rule hid it


def test_outage_covering_both_technologies_still_explains():
    _, a = verdict_at("area_outage", 3)
    assert a.verdict is Verdict.NETWORK_EVENT and any("4G, 5G outage" in r for r in a.reasons)


def test_evaluate_is_repeatable_and_reports_calibration():
    from lifeline.evaluate import evaluate
    a = evaluate(12, 7)
    scenario("known_blackspot")                      # something else running in between must not change results
    b = evaluate(12, 7)
    assert a == b
    assert sum(d["n"] for d in a["calibration"].values()) == 12


def test_sensitivity_hooks_change_only_what_they_should():
    from lifeline.evaluate import evaluate
    base, t45 = evaluate(12, 7), evaluate(12, 7, timer_min=45)
    assert base["ours"] == t45["ours"]               # the service's timer does not affect Lifeline Link


# ---------------------------------------------------------------- phone signal log, called in OK, single officer

def test_signal_log_comes_from_the_phone_not_the_mdt():
    from lifeline.simulator import EvidenceCollector, make_incident
    inc = make_incident("APP_FAULT", {"duration_min": 10})          # MDT-only crew
    ev = EvidenceCollector(inc.world).collect(inc.focal, inc.silence_start + timedelta(minutes=3))
    assert ev.signal_last_dbm is None and ev.signal_drop_db is None


def test_crew_calling_in_ok_holds_then_expires():
    res = run_incident(scenario("crew_calls_in_ok"))
    s = res.incident.silence_start
    assert res.at(s + timedelta(minutes=3)).verdict is Verdict.NEEDS_ATTENTION      # before the call
    a = res.at(s + timedelta(minutes=5))
    assert a.verdict is Verdict.EXPECTED_QUIET and "phoned in" in a.reasons[0]
    from lifeline.simulator import make_incident
    inc = make_incident("INCIDENT", {"called_in_min": 2})           # called in, then something goes wrong
    res = run_incident(inc)
    assert res.at(inc.silence_start + timedelta(minutes=20)).verdict is Verdict.EXPECTED_QUIET
    assert res.at(inc.silence_start + timedelta(minutes=33)).verdict is Verdict.NEEDS_ATTENTION   # hold over


def test_duress_and_unanswered_radio_override_a_call_in():
    import dataclasses
    from lifeline.classifier import classify
    from lifeline.simulator import EvidenceCollector
    inc = scenario("crew_calls_in_ok")
    ev = EvidenceCollector(inc.world).collect(inc.focal, inc.silence_start + timedelta(minutes=6))
    assert ev.called_in
    assert classify(dataclasses.replace(ev, radio="no_answer")).verdict is Verdict.NEEDS_ATTENTION


def test_single_officer_window_is_shorter():
    res = run_incident(scenario("single_officer_indoors"))
    first = res.first_escalation(True)
    assert first is not None and first - res.incident.silence_start <= timedelta(minutes=16)
    from lifeline.simulator import make_incident
    crewed = run_incident(make_incident("INDOOR", {"duration_min": 22, "job": "fall"}))
    assert crewed.first_escalation(True) is None                    # a two-person crew gets the full 25 min


# ---------------------------------------------------------------- planned vs unplanned label, state in capitals

def test_network_event_says_planned_or_unplanned():
    _, planned = verdict_at("planned_maintenance", 3)
    assert planned.verdict is Verdict.NETWORK_EVENT and planned.detail == "planned maintenance"
    assert "Network event · planned maintenance" in planned.summary()
    assert any("scheduled to end" in r for r in planned.reasons)
    assert verdict_at("area_outage", 3)[1].detail == "unplanned outage"
    assert verdict_at("area_outage_unlisted", 3)[1].detail == "outage not yet listed"
    assert verdict_at("known_blackspot", 3)[1].detail is None


def test_state_is_sent_in_capitals():
    from lifeline.adapters import AvailabilityClient
    from lifeline.adapters.base import ApiResponse
    from lifeline.models import AreaQuery, Source
    seen = {}
    class T:
        source = Source.SANDBOX_FIXTURE
        def send(self, req):
            seen.update(req.params); return ApiResponse(200, {"past": [], "current": [], "near_future": [], "far_future": []})
    AvailabilityClient(T()).status(AreaQuery("Norwood", " sa ", "5067"))
    assert seen["state"] == "SA"


def test_cli_agent_prints_checks_proposals_and_note(capsys):
    from lifeline.cli import agent
    agent("unexplained_silence")
    out = capsys.readouterr().out
    assert "Rules verdict (the agent cannot change it): AMB-14 — Needs attention" in out
    assert "Location Retrieval" in out and "needs dispatcher approval" in out and "Drafted note" in out


# ---------------------------------------------------------------- scene geofence

def test_scene_geofence_scenarios():
    _, a = verdict_at("vehicle_leaves_without_crew", 2)
    assert a.verdict is Verdict.NEEDS_ATTENTION and any("without the crew" in r for r in a.reasons)
    _, b = verdict_at("arrives_then_speeds_away", 2)
    assert b.verdict is Verdict.NEEDS_ATTENTION and any("left at speed" in r for r in b.reasons)
    _, c = verdict_at("leaves_scene_no_status", 3)          # slow, long after arrival: a prompt, not an alarm
    assert c.verdict is Verdict.REVIEW
    _, d = verdict_at("officer_wanders_from_scene", 5)
    assert d.verdict is Verdict.REVIEW and any("crew phone is" in r for r in d.reasons)
    assert verdict_at("officer_wanders_from_scene", 1)[1].verdict is Verdict.OK      # still inside the fence


def test_geofence_only_applies_on_scene():
    assert verdict_at("mdt_app_frozen", -1)[1].verdict is Verdict.OK                 # moving while transporting is normal
    assert verdict_at("indoor_gap", -1)[1].verdict is Verdict.OK                     # on scene, inside the fence
