"""Adapters against the responses captured from the TDev sandbox on 21 Nov 2026."""
from datetime import datetime, timezone

import pytest

from lifeline.adapters import (ApiRequest, AvailabilityClient, ConnectivityClient, FixtureTransport, LiveTransport,
                               LocationRetrievalClient, LocationVerificationClient)
from lifeline.adapters.connectivity import parse_event, parse_subscription_response
from lifeline.models import AreaQuery, ErrorCategory, LatLon, OutageStatus, Source, VerificationVerdict

UTC = timezone.utc
CAPTURE = datetime(2026, 11, 21, 7, 34, tzinfo=UTC)   # ~17:34 Brisbane
PENRITH = AreaQuery("Penrith", "NSW", "2750")


def fx(**scenario):
    return FixtureTransport(scenario=scenario)


# ------------------------------------------------------------ network availability

def test_planned_penrith_parses_with_timezones():
    r = AvailabilityClient(fx(), clock=lambda: CAPTURE).status(PENRITH)
    assert r.status is OutageStatus.PLANNED_UPCOMING
    assert r.source is Source.SANDBOX_FIXTURE
    near = [o for o in r.outages if o.bucket == "near_future"][0]
    # 14:15:06 Sydney (UTC+11 in November) == 03:15:06 UTC == 13:15:06 Brisbane
    assert near.start == datetime(2026, 11, 26, 3, 15, 6, tzinfo=UTC)
    assert (near.end - near.start).total_seconds() == near.duration_s == 13305
    assert near.technology == "5G" and near.is_planned is True


def test_planned_outage_becomes_current_when_window_starts():
    during = datetime(2026, 11, 26, 4, 0, tzinfo=UTC)
    r = AvailabilityClient(fx(), clock=lambda: during).status(PENRITH)
    assert r.status is OutageStatus.CURRENT_PLANNED


def test_unsupported_location_is_none_listed_with_caveat_not_healthy():
    r = AvailabilityClient(fx(), clock=lambda: CAPTURE).status(AreaQuery("Toowoomba City", "QLD", "4350"))
    assert r.status is OutageStatus.NONE_LISTED
    assert "not proof" in r.note


def test_availability_error_is_unknown_and_client_bug():
    r = AvailabilityClient(fx(network_availability="error_invalid_suburb_400"), clock=lambda: CAPTURE).status(PENRITH)
    assert r.status is OutageStatus.UNKNOWN
    assert r.error.code == "INVALID_ARGUMENT" and r.error.is_client_bug


def test_live_transport_url_encodes_suburb_spaces():
    t = LiveTransport(token="x")
    url = t.build_url(ApiRequest("network_availability", "GET", "/network-availability/v1/status",
                                 params={"suburb": "Toowoomba City", "state": "QLD", "postcode": "4350"}))
    assert "suburb=Toowoomba%20City" in url and " " not in url


# ------------------------------------------------------------ loss of connectivity

def test_create_and_list_subscriptions():
    c = ConnectivityClient(fx())
    created = c.subscribe(["0412345678", "+61912345678"], "https://example.com/notifications")
    assert [s.msisdn for s in created.subscriptions] == ["61412345678", "61912345678"]
    assert all(s.item_status == 201 for s in created.subscriptions)
    assert created.as_of.year == 2026
    listed = c.list()
    assert len(listed.subscriptions) == 5 and listed.limit == 100
    assert all(s.item_status is None for s in listed.subscriptions)


def test_partial_success_207_from_portal_description():
    # Body constructed from the portal's 207 description (not yet captured verbatim).
    body = {"message": "partial_success", "subscriptions": [
        {"subscriptionId": "a", "msisdn": "61412345678", "status": 201}],
        "errors": [{"code": "AUTHORIZATION_ERROR", "status": 403, "msisdn": "61400000403"},
                   {"code": "SUBSCRIPTION_EXISTS", "status": 409, "msisdn": "61400000409"}]}
    b = parse_subscription_response(207, body, Source.SANDBOX_FIXTURE)
    assert b.partial
    cats = {e.subject: e.category for e in b.errors}
    assert cats == {"61400000403": ErrorCategory.NOT_MONITORED, "61400000409": ErrorCategory.ALREADY_EXISTS}


def test_event_parser_accepts_flat_and_cloudevent_shapes():
    a = parse_event({"msisdn": "61412345678", "eventTime": "2026-11-21T07:00:00Z", "reason": "x"})
    b = parse_event({"time": "2026-11-21T07:00:00Z", "type": "loss",
                     "data": {"device": {"phoneNumber": "+61412345678"}}})
    assert a.msisdn == b.msisdn == "61412345678" and a.event_time == b.event_time


# ------------------------------------------------------------ location retrieval

def test_circle_and_polygon():
    c = LocationRetrievalClient(fx(), clock=lambda: CAPTURE)
    circle = c.retrieve("0412345678")
    assert circle.available and circle.area.area_type == "CIRCLE" and circle.area.radius_m == 800
    poly = c.retrieve("+61400002001")   # sandbox trigger -> polygon
    assert poly.area.area_type == "POLYGON" and len(poly.area.boundary) == 4
    assert 0.33e6 < poly.area.area_m2 < 0.37e6          # ~670 m x ~530 m
    assert poly.area.centroid.lat == pytest.approx(-37.8136, abs=1e-4)
    assert poly.area.worst_case_radius_m > 300


@pytest.mark.parametrize("name,code,cat", [
    ("unable_to_locate_422", "UNABLE_TO_LOCATE", ErrorCategory.NO_LOCATION),
    ("unable_to_fulfil_max_age_422", "UNABLE_TO_FULFILL_MAX_AGE", ErrorCategory.CONSTRAINT_NOT_MET),
    ("unable_to_fulfil_max_surface_422", "UNABLE_TO_FULFILL_MAX_SURFACE", ErrorCategory.CONSTRAINT_NOT_MET),
    ("service_not_applicable_422", "SERVICE_NOT_APPLICABLE", ErrorCategory.NOT_ELIGIBLE),
    ("unsupported_identifier_422", "UNSUPPORTED_IDENTIFIER", ErrorCategory.NOT_ELIGIBLE),
    ("missing_identifier_422", "MISSING_IDENTIFIER", ErrorCategory.CLIENT_BUG),
    ("identifier_not_found_404", "IDENTIFIER_NOT_FOUND", ErrorCategory.NOT_MONITORED),
    ("permission_denied_403", "PERMISSION_DENIED", ErrorCategory.NOT_MONITORED),
    ("invalid_argument_400", "INVALID_ARGUMENT", ErrorCategory.CLIENT_BUG),
])
def test_retrieval_errors(name, code, cat):
    r = LocationRetrievalClient(fx(location_retrieval=name), clock=lambda: CAPTURE).retrieve("0412345678")
    assert not r.available and r.error.code == code and r.error.category is cat


# ------------------------------------------------------------ location verification

@pytest.mark.parametrize("name,verdict,rate", [
    ("device_in_area_200", VerificationVerdict.TRUE, None),
    ("device_not_in_area_200", VerificationVerdict.FALSE, None),
    ("device_partly_in_area_200", VerificationVerdict.PARTIAL, 74),
])
def test_verification_verdicts(name, verdict, rate):
    r = LocationVerificationClient(fx(location_verification=name)).verify("0412345678", LatLon(-33.75, 150.69), 600)
    assert r.verdict is verdict and r.match_rate == rate and r.error is None


@pytest.mark.parametrize("name,cat", [
    ("invalid_area_422", ErrorCategory.CLIENT_BUG),
    ("area_not_covered_422", ErrorCategory.AREA_NOT_COVERED),
    ("out_of_range_400", ErrorCategory.CLIENT_BUG),
    ("unable_to_locate_422", ErrorCategory.NO_LOCATION),
    ("permission_denied_403", ErrorCategory.NOT_MONITORED),
])
def test_verification_errors(name, cat):
    r = LocationVerificationClient(fx(location_verification=name)).verify("0412345678", LatLon(-33.75, 150.69), 600)
    assert r.verdict is VerificationVerdict.UNKNOWN and r.error.category is cat
