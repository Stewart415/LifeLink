"""Transports: one request/response contract, three backends.

- LiveTransport     -> real TDev sandbox (token from TELSTRA_SANDBOX_TOKEN, never committed)
- FixtureTransport  -> replays responses captured from the sandbox portal (fixtures/)
- SimTransport      -> the simulator answers in the same raw API shapes (lifeline/simulator.py)

Adapters only ever see ApiRequest/ApiResponse, so the same parser is exercised by all three.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from ..models import Source

BASE_URL = "https://prod.okapi.ogw.evolve.okapi.telstra.com/telstradev/v1/sandbox"
FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures"


@dataclass(frozen=True)
class ApiRequest:
    api: str
    method: str
    path: str
    params: dict[str, str] | None = None
    body: dict[str, Any] | None = None


@dataclass(frozen=True)
class ApiResponse:
    status: int
    body: Any


class Transport(Protocol):
    source: Source

    def send(self, req: ApiRequest) -> ApiResponse: ...


class LiveTransport:
    """Real HTTP calls. Points at the TDev sandbox by default, or at the local mock server
    (``base_url="http://127.0.0.1:8787"``): only the base URL changes."""

    def __init__(self, token: str | None = None, base_url: str = BASE_URL, timeout: float = 15.0,
                 source: Source = Source.SANDBOX_LIVE):
        self.token = token or os.environ.get("TELSTRA_SANDBOX_TOKEN")
        if not self.token:
            raise RuntimeError("Set TELSTRA_SANDBOX_TOKEN (in .env, never committed) to use the live sandbox.")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.source = source
        host = urlsplit(self.base_url).hostname or ""
        # Never send local mock-server traffic through a corporate proxy.
        self._open = build_opener(ProxyHandler({})).open if host in ("127.0.0.1", "localhost") else urlopen

    def build_url(self, req: ApiRequest) -> str:
        url = self.base_url + req.path
        if req.params:
            # quote_via=quote encodes spaces as %20: "Toowoomba City" -> "Toowoomba%20City".
            # The sandbox rejects unencoded reserved characters (INVALID_ARGUMENT).
            url += "?" + urlencode(req.params, quote_via=quote)
        return url

    def send(self, req: ApiRequest) -> ApiResponse:
        cid = str(uuid.uuid4())
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            "Accept-Charset": "utf-8",
            "Content-Language": "en-au",
            "correlation-id": cid,   # Loss of Connectivity / Network Availability
            "x-correlator": cid,     # location APIs (echoed back on success)
        }
        data = json.dumps(req.body).encode() if req.body is not None else None
        http_req = Request(self.build_url(req), data=data, headers=headers, method=req.method)
        try:
            with self._open(http_req, timeout=self.timeout) as resp:
                return ApiResponse(resp.status, _json_or_text(resp.read()))
        except HTTPError as e:
            return ApiResponse(e.code, _json_or_text(e.read()))
        except URLError as e:
            return ApiResponse(0, {"code": "TRANSPORT_ERROR", "message": str(e.reason)})


def _json_or_text(raw: bytes) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {"code": "NON_JSON_RESPONSE", "message": raw[:300].decode(errors="replace")}


class FixtureTransport:
    """Replays captured sandbox responses. ``scenario`` forces a fixture per API, e.g.
    FixtureTransport(scenario={"location_verification": "device_partly_in_area_200"})."""

    source = Source.SANDBOX_FIXTURE

    RETRIEVAL_TRIGGERS = {
        "+61400002001": "polygon_200",
        "+61400000403": "permission_denied_403",
        "+61400000404": "identifier_not_found_404",
    }

    # Responses recorded from the real sandbox by ``python3 -m lifeline.live`` (fixtures/live/) that
    # replace the portal captures once they exist.
    LIVE_RECORDINGS = {
        ("network_availability", "planned_penrith_200"): "penrith",
        ("loss_of_connectivity", "create_201"): "create",
        ("loss_of_connectivity", "list_200"): "list",
        ("location_retrieval", "circle_200"): "circle",
        ("location_retrieval", "polygon_200"): "polygon",
        ("location_verification", "device_in_area_200"): "in_area_2km",
    }

    def __init__(self, root: Path = FIXTURE_DIR, scenario: dict[str, str] | None = None, prefer_live: bool = True):
        self.root = Path(root)
        self.scenario = dict(scenario or {})
        self.prefer_live = prefer_live
        self.used: list[str] = []          # which file answered each request (for the demo log)

    def load(self, api: str, name: str) -> ApiResponse:
        data = json.loads((self.root / api / f"{name}.json").read_text())
        resp = ApiResponse(int(data["status"]), data["body"])
        live_name = self.LIVE_RECORDINGS.get((api, name))
        live = self.root / "live" / api / f"{live_name}.json" if live_name else None
        if self.prefer_live and live is not None and live.exists():
            rec = json.loads(live.read_text())
            # Only use a recording that succeeded the same way (a 401 from an expired token is not a response shape).
            if int(rec.get("status", 0)) == resp.status:
                self.used.append(f"live/{api}/{live_name}")
                return ApiResponse(int(rec["status"]), rec["body"])
        self.used.append(f"{api}/{name}")
        return resp

    def send(self, req: ApiRequest) -> ApiResponse:
        name = self.scenario.get(req.api) or self._route(req)
        return self.load(req.api, name)

    def _route(self, req: ApiRequest) -> str:
        if req.api == "network_availability":
            p = req.params or {}
            if (p.get("suburb", "").lower(), p.get("postcode")) == ("penrith", "2750"):
                return "planned_penrith_200"
            # The sandbox returns four empty lists for any location it doesn't recognise.
            return "no_records_200"
        if req.api == "loss_of_connectivity":
            if req.method == "POST":
                return "create_201"
            if req.method == "GET" and req.path.rstrip("/").endswith("subscriptions"):
                return "list_200"
            raise LookupError("No fixture captured for GET-by-id / DELETE yet; pass scenario=… or add one.")
        if req.api == "location_retrieval":
            phone = (req.body or {}).get("device", {}).get("phoneNumber", "")
            if phone in self.RETRIEVAL_TRIGGERS:
                return self.RETRIEVAL_TRIGGERS[phone]
            if phone.startswith("+614000042"):
                raise LookupError("Which 422 each trigger +6140000422{1..4} returns isn't confirmed; "
                                  "pass scenario={'location_retrieval': '<fixture name>'}.")
            return "circle_200"   # any other valid number returns the fixed Melbourne CBD circle
        if req.api == "location_verification":
            return "device_in_area_200"
        raise LookupError(f"No fixture route for {req.api}")


MOCK_BASE_URL = "http://127.0.0.1:8787"


def make_transport(mode: str | None = None) -> Transport:
    """Pick the transport from USE_MOCK (default: recorded responses).

    USE_MOCK=1 / fixtures  replay recorded responses (real sandbox recordings when present)
    USE_MOCK=server        real HTTP calls to the local mock server (MOCK_BASE_URL, default 127.0.0.1:8787)
    USE_MOCK=0 / live      real HTTP calls to the Telstra sandbox (needs TELSTRA_SANDBOX_TOKEN)
    """
    mode = (mode or os.environ.get("USE_MOCK", "1")).strip().lower()
    if mode in ("1", "true", "yes", "fixtures"):
        return FixtureTransport()
    if mode == "server":
        return LiveTransport(token="mock-token", base_url=os.environ.get("MOCK_BASE_URL", MOCK_BASE_URL),
                             source=Source.MOCK_SERVER)
    if mode in ("0", "false", "no", "live"):
        return LiveTransport()
    raise ValueError(f"USE_MOCK={mode!r}: use 1 (recorded), server (local mock server) or 0 (real sandbox)")
