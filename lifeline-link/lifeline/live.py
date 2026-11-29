"""Probe the real TDev sandbox: one or more real calls per API, checked against our parsers.

    python3 -m lifeline.live

It asks for your sandbox token (typing is hidden), or reads TELSTRA_SANDBOX_TOKEN from the
environment or a .env file. The token is never printed or saved.

For every call it saves the response to fixtures/live/<api>/<name>.json and a curl with the token
replaced by <TOKEN> (for the demo video), runs the response through the project's parser, and
writes results/live_probe.md saying what worked and which assumptions in the code were right.
"""
from __future__ import annotations

import getpass
import json
import os
import shlex
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .adapters.availability import parse_status_response
from .adapters.base import BASE_URL
from .adapters.connectivity import parse_subscription_response
from .adapters.location_retrieval import parse_retrieval_response
from .adapters.location_verification import parse_verification_response
from .models import AreaQuery, Source

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "fixtures" / "live"
NOW = lambda: datetime.now(timezone.utc)
MELBOURNE = {"latitude": -37.8136, "longitude": 144.9631}   # the sandbox's fixed sample location


def get_token() -> str:
    tok = os.environ.get("TELSTRA_SANDBOX_TOKEN")
    env = ROOT / ".env"
    if not tok and env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("TELSTRA_SANDBOX_TOKEN="):
                tok = line.split("=", 1)[1].strip().strip("\"'")
    if not tok:
        tok = getpass.getpass("Paste your sandbox token (hidden), then press Enter: ")
    return clean_token(tok)


def clean_token(raw: str) -> str:
    """Strip what tends to come along when copying from the portal: 'Token:', 'Bearer', quotes, spaces."""
    tok = (raw or "").strip().strip("\"'")
    for prefix in ("Authorization:", "Token:", "Bearer"):
        if tok.lower().startswith(prefix.lower()):
            tok = tok[len(prefix):].strip()
    tok = tok.split()[0] if tok.split() else ""
    tok = tok.strip("\"'")
    if not tok:
        sys.exit("No token given.")
    # Show only the length and shape, never the token itself.
    print(f"Token received: {len(tok)} characters, letters and digits only: {tok.isalnum()}.")
    if len(tok) < 20:
        print("That looks too short for a sandbox token. Copy the whole string after 'Token:' in the portal.")
    return tok


def call(token: str, method: str, path: str, params: dict | None = None, body: dict | None = None,
         correlation: str | None = None, x_correlator: bool = False) -> tuple[int, object, str]:
    url = BASE_URL + path + ("?" + urlencode(params, quote_via=quote) if params else "")
    cid = correlation or str(uuid.uuid4())
    headers = {"Accept": "application/json", "Content-Type": "application/json", "Accept-Charset": "utf-8",
               "Content-Language": "en-au"}
    headers["x-correlator" if x_correlator else "correlation-id"] = cid
    curl = f"curl -X {method} {shlex.quote(url)} " + " ".join(f"-H {shlex.quote(k + ': ' + v)}" for k, v in headers.items())
    curl += " -H 'Authorization: Bearer <TOKEN>'" + (f" -d {shlex.quote(json.dumps(body))}" if body is not None else "")
    req = Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                  headers={**headers, "Authorization": f"Bearer {token}"})
    try:
        with urlopen(req, timeout=20) as r:
            raw, status = r.read(), r.status
    except HTTPError as e:
        raw, status = e.read(), e.code
    except URLError as e:
        return 0, {"code": "TRANSPORT_ERROR", "message": str(e.reason)}, curl
    try:
        return status, (json.loads(raw) if raw else {}), curl
    except ValueError:
        return status, {"code": "NON_JSON_RESPONSE", "message": raw[:300].decode(errors="replace")}, curl


class Probe:
    def __init__(self, token: str):
        self.token = token
        self.rows: list[tuple[str, str, int, str]] = []   # api, name, status, finding
        self.findings: list[str] = []

    def do(self, api: str, name: str, check, *args, **kw):
        status, body, curl = call(self.token, *args, **kw)
        d = OUT / api
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.json").write_text(json.dumps(
            {"status": status, "body": body, "captured": NOW().isoformat(timespec="seconds"), "curl": curl}, indent=2) + "\n")
        try:
            finding = check(status, body)
        except Exception as e:                      # a parser crash is itself a finding
            finding = f"PARSER ERROR: {type(e).__name__}: {e}"
        self.rows.append((api, name, status, finding))
        print(f"  {status:>3}  {api}/{name}: {finding}")
        return status, body


def run(token: str) -> Probe:
    p = Probe(token)

    print("\nNetwork Availability")
    def na(q):
        def check(status, body):
            r = parse_status_response(q, status, body, Source.SANDBOX_LIVE, NOW())
            if r.error:
                return f"error {r.error.code}: {r.error.message[:90]}"
            filled = {b: len(body.get(b) or []) for b in ("past", "current", "near_future", "far_future")}
            unplanned = [o for o in r.outages if o.is_planned is False]
            return f"{r.status.value}; records {filled}" + ("; UNPLANNED record captured" if unplanned else "")
        return check
    pen = AreaQuery("Penrith", "NSW", "2750")
    s, _ = p.do("network_availability", "penrith", na(pen), "GET", "/network-availability/v1/status",
                params={"suburb": "Penrith", "state": "NSW", "postcode": "2750"})
    p.findings.append("Network Availability params `suburb`, `state`, `postcode`: "
                      + ("accepted." if s == 200 else f"NOT accepted as sent (HTTP {s}); see fixtures/live."))
    too = AreaQuery("Toowoomba City", "QLD", "4350")
    p.do("network_availability", "toowoomba_city", na(too), "GET", "/network-availability/v1/status",
         params={"suburb": "Toowoomba City", "state": "QLD", "postcode": "4350"})
    p.do("network_availability", "penrith_suburb_only", na(pen), "GET", "/network-availability/v1/status",
         params={"suburb": "Penrith"})

    print("\nIoT Loss of Connectivity")
    def loc(status, body):
        b = parse_subscription_response(status, body, Source.SANDBOX_LIVE)
        return f"{len(b.subscriptions)} subscriptions, {len(b.errors)} errors" + (
            " (" + ", ".join(e.code for e in b.errors) + ")" if b.errors else "")
    sub = lambda nums: {"monitoringType": "LOSS_OF_CONNECTIVITY", "subscriptions": [
        {"msisdn": nums, "notificationDestination": "https://example.com/notifications"}]}
    path = "/loss-of-connectivity/v0/subscriptions"
    # The portal selected scenarios with fixed correlation-ids; plain calls use a random one.
    p.do("loss_of_connectivity", "create", loc, "POST", path, body=sub(["61412345678", "61912345678"]),
         correlation="00000201-0000-4000-8000-000000000000")
    p.do("loss_of_connectivity", "create_partial", loc, "POST", path,
         body=sub(["61412345678", "61400000403", "61400000409"]), correlation="00000207-0000-4000-8000-000000000000")
    p.do("loss_of_connectivity", "create_random_correlation", loc, "POST", path, body=sub(["61412340001"]))
    p.do("loss_of_connectivity", "list", loc, "GET", path, correlation="00000200-0000-4000-8000-000000000000")
    sid = "00000000-0000-4000-8000-061412345678"
    p.do("loss_of_connectivity", "get_by_id", loc, "GET", f"{path}/{sid}")
    p.do("loss_of_connectivity", "delete", lambda s, b: "deleted" if 200 <= s < 300 else f"body {str(b)[:90]}",
         "DELETE", f"{path}/{sid}")

    print("\nBeta Location Retrieval")
    def lr(num):
        def check(status, body):
            r = parse_retrieval_response(num, status, body, Source.SANDBOX_LIVE, NOW())
            if r.available:
                return f"{r.area.area_type} ±{int(r.area.worst_case_radius_m)} m, {int(r.age_s or 0)} s old"
            return f"{r.error.code} ({r.error.category.value})"
        return check
    rp = "/location-retrieval/retrieve"
    dev = lambda n: {"device": {"phoneNumber": n}}
    p.do("location_retrieval", "circle", lr("+61412345678"), "POST", rp, body=dev("+61412345678"), x_correlator=True)
    p.do("location_retrieval", "own_test_number", lr("+61412340001"), "POST", rp, body=dev("+61412340001"), x_correlator=True)
    p.do("location_retrieval", "polygon", lr("+61400002001"), "POST", rp, body=dev("+61400002001"), x_correlator=True)
    p.do("location_retrieval", "tight_100m", lr("+61412345678"), "POST", rp,
         body={**dev("+61412345678"), "maxSurface": 31416}, x_correlator=True)
    mapping = []
    for n in ("+61400000403", "+61400000404", "+61400004221", "+61400004222", "+61400004223", "+61400004224"):
        _, body = p.do("location_retrieval", f"trigger_{n[1:]}", lr(n), "POST", rp, body=dev(n), x_correlator=True)
        mapping.append(f"`{n}` -> `{body.get('code') if isinstance(body, dict) else '?'}`")
    p.findings.append("Location Retrieval trigger numbers: " + ", ".join(mapping))

    print("\nBeta Location Verification")
    def lv(status, body):
        r = parse_verification_response("+61412345678", status, body, Source.SANDBOX_LIVE)
        if r.error:
            return f"{r.error.code} ({r.error.category.value}): {r.error.message[:80]}"
        return f"{r.verdict.value}" + (f" matchRate {r.match_rate}" if r.match_rate is not None else "")
    area = lambda radius: {"areaType": "CIRCLE", "center": MELBOURNE, "radius": radius}
    vp = "/location-verification/verify"
    s, _ = p.do("location_verification", "in_area_2km", lv, "POST", vp,
                body={**dev("+61412345678"), "area": area(2000)}, x_correlator=True)
    p.findings.append("Location Verification path `/location-verification/verify` and CAMARA body: "
                      + ("accepted." if s == 200 else f"NOT accepted as sent (HTTP {s}). Paste the portal's curl for "
                         "'Device in area (200)' so the adapter can be corrected."))
    p.do("location_verification", "small_area_50m", lv, "POST", vp,
         body={**dev("+61412345678"), "area": area(50)}, x_correlator=True)
    p.do("location_verification", "far_away_area", lv, "POST", vp,
         body={**dev("+61412345678"), "area": {"areaType": "CIRCLE", "center": {"latitude": -33.7507, "longitude": 150.6877},
                                                "radius": 2000}}, x_correlator=True)
    return p


def write_report(p: Probe) -> Path:
    ok = sum(1 for r in p.rows if 200 <= r[2] < 300)
    if all(r[2] == 401 for r in p.rows):
        p.findings.insert(0, "Every call returned 401: the token was refused, so none of the findings below "
                             "say anything about the request formats.")
    lines = ["# Live sandbox probe", "", f"Run {NOW().isoformat(timespec='seconds')} against the TDev sandbox. "
             f"{ok} of {len(p.rows)} calls returned 2xx (some calls are meant to return errors).", "",
             "| API | Call | HTTP | Parsed as |", "|---|---|---|---|"]
    lines += [f"| {a} | {n} | {s} | {f} |" for a, n, s, f in p.rows]
    lines += ["", "## Findings", ""] + [f"- {f}" for f in p.findings]
    lines += ["", "Responses and token-free curl commands are in `fixtures/live/`."]
    out = ROOT / "results" / "live_probe.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    return out


def main() -> None:
    p = run(get_token())
    out = write_report(p)
    if all(r[2] == 0 for r in p.rows):
        print("\nNo call reached the sandbox. Check your internet connection.")
    elif all(r[2] == 401 for r in p.rows):
        print("\nEvery call was refused with 401 (Authorisation required): the sandbox did not accept the token.\n"
              "Generate a new token and run this again straight away. If it still fails, run the portal's own curl\n"
              "command in Terminal (see the instructions in the chat) to check whether the token works outside the portal.")
    print(f"\nSaved {len(p.rows)} responses to fixtures/live/ and a summary to {out.relative_to(ROOT)}")
    print("Paste results/live_probe.md into the chat (it contains no token).")


if __name__ == "__main__":
    main()
