"""The local mock server: real HTTP, same answers, gateway-style auth."""
import json
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from lifeline.adapters import (AvailabilityClient, FixtureTransport, LiveTransport, LocationRetrievalClient,
                               make_transport)
from lifeline.adapters.base import ApiRequest
from lifeline.mockserver import MockServer
from lifeline.models import AreaQuery, OutageStatus, Source

OPEN = build_opener(ProxyHandler({})).open


@pytest.fixture
def server():
    s = MockServer(FixtureTransport().send, port=0).start()
    yield s
    s.stop()


def test_recorded_responses_over_http(server):
    t = LiveTransport(token="mock-token", base_url=server.base_url, source=Source.MOCK_SERVER)
    r = AvailabilityClient(t).status(AreaQuery("Penrith", "NSW", "2750"))
    assert r.status in (OutageStatus.PLANNED_UPCOMING, OutageStatus.CURRENT_PLANNED) and r.source is Source.MOCK_SERVER
    loc = LocationRetrievalClient(t).retrieve("+61400002001")              # sandbox trigger number -> polygon
    assert loc.available and loc.area.area_type == "POLYGON"
    assert server.calls[0][2] == 200


def test_missing_token_gets_gateway_401(server):
    req = Request(server.base_url + "/location-retrieval/retrieve", method="POST", data=b"{}",
                  headers={"Content-Type": "application/json"})
    with pytest.raises(Exception) as e:
        OPEN(req)
    assert e.value.code == 401 and "Authorisation required" in e.value.read().decode()


def test_sandbox_prefix_and_unknown_path(server):
    t = LiveTransport(token="x", base_url=server.base_url + "/telstradev/v1/sandbox")
    assert t.send(ApiRequest("network_availability", "GET", "/network-availability/v1/status",
                             {"suburb": "Penrith", "state": "NSW", "postcode": "2750"})).status == 200
    assert t.send(ApiRequest("x", "GET", "/nope")).status == 404


def test_scenario_over_http_matches_in_process():
    from lifeline.evaluate import run_incident
    from lifeline.simulator import EvidenceCollector, scenario
    a = run_incident(scenario("unexplained_silence"))
    inc = scenario("unexplained_silence")
    holder = {}
    now = lambda: holder["c"].now if "c" in holder else inc.silence_start
    s = MockServer(lambda req: inc.world.handle(req, now()), port=0).start()
    try:
        holder["c"] = EvidenceCollector(inc.world, transport=LiveTransport(token="x", base_url=s.base_url,
                                                                           source=Source.MOCK_SERVER))
        b = run_incident(inc, collector=holder["c"])
        assert all(st < 500 for _, _, st in s.calls) and len(s.calls) > 50
    finally:
        s.stop()
    assert [x[1].verdict for x in a.timeline] == [x[1].verdict for x in b.timeline]


def test_make_transport_modes(monkeypatch):
    monkeypatch.delenv("USE_MOCK", raising=False)
    assert isinstance(make_transport(), FixtureTransport)
    m = make_transport("server")
    assert m.source is Source.MOCK_SERVER and m.base_url.startswith("http://127.0.0.1")
    monkeypatch.setenv("TELSTRA_SANDBOX_TOKEN", "abc")
    assert make_transport("0").source is Source.SANDBOX_LIVE
    with pytest.raises(ValueError):
        make_transport("maybe")


def test_fixtures_prefer_successful_live_recordings(tmp_path):
    import shutil
    from lifeline.adapters.base import FIXTURE_DIR
    root = tmp_path / "fixtures"
    shutil.copytree(FIXTURE_DIR, root, ignore=shutil.ignore_patterns("live"))
    live = root / "live" / "location_retrieval"
    live.mkdir(parents=True)
    rec = {"status": 200, "body": {"lastLocationTime": "2026-11-22T00:00:00Z", "area": {"areaType": "CIRCLE",
           "center": {"latitude": -37.0, "longitude": 145.0}, "radius": 650}}}
    (live / "circle.json").write_text(json.dumps(rec))
    r = LocationRetrievalClient(FixtureTransport(root)).retrieve("0412345678")
    assert r.area.radius_m == 650                                          # real recording used
    (live / "circle.json").write_text(json.dumps({"status": 401, "body": {"okapi_error": "x"}}))
    r = LocationRetrievalClient(FixtureTransport(root)).retrieve("0412345678")
    assert r.area.radius_m == 800                                          # a 401 recording is ignored
