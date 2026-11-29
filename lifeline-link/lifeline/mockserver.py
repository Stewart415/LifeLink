"""Local mock of the four Telstra sandbox APIs, served over real HTTP.

    python3 -m lifeline.mockserver                              # replay recorded responses
    python3 -m lifeline.mockserver --scenario known_blackspot   # answer from a scenario timeline

Then point the app at it: USE_MOCK=server (or LiveTransport(base_url="http://127.0.0.1:8787")).
Switching to the real sandbox later only changes the base URL (USE_MOCK=0).

Same paths as the sandbox, with or without the /telstradev/v1/sandbox prefix:
  GET    /network-availability/v1/status?suburb=&state=&postcode=
  POST   /loss-of-connectivity/v0/subscriptions      GET (list), GET/DELETE /{id}
  POST   /location-retrieval/retrieve
  POST   /location-verification/verify
Requests without a bearer token get the gateway's 401, as the real sandbox does.

Scenario mode: simulated time starts 2 minutes before the crew goes quiet and runs at --speed
times real time. GET /_sim/clock shows it; POST /_sim/clock {"time": "<ISO>"} jumps to a moment.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qsl, urlsplit

from .adapters.base import ApiRequest, ApiResponse, FixtureTransport
from .timeutil import local, parse_iso, to_iso_z

PREFIX = "/telstradev/v1/sandbox"
Backend = Callable[[ApiRequest], ApiResponse]


def route(method: str, path: str) -> str | None:
    if path.startswith(PREFIX):
        path = path[len(PREFIX):]
    if path == "/network-availability/v1/status" and method == "GET":
        return "network_availability"
    if path.startswith("/loss-of-connectivity/v0/subscriptions"):
        return "loss_of_connectivity"
    if path == "/location-retrieval/retrieve" and method == "POST":
        return "location_retrieval"
    if path == "/location-verification/verify" and method == "POST":
        return "location_verification"
    return None


class MockServer:
    def __init__(self, backend: Backend, port: int = 8787, clock: "SimClock | None" = None, quiet: bool = True):
        self.backend, self.clock, self.quiet = backend, clock, quiet
        self.calls: list[tuple[str, str, int]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                cid = self.headers.get("x-correlator")
                if cid and 200 <= status < 300:
                    self.send_header("x-correlator", cid)
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method: str) -> None:
                parts = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if parts.path == "/_health":
                    return self._send(200, {"status": "ok"})
                if parts.path == "/_sim/clock" and outer.clock is not None:
                    if method == "POST":
                        outer.clock.set(parse_iso(json.loads(raw or b"{}")["time"]))
                    return self._send(200, {"time": to_iso_z(outer.clock()), "brisbane": local(outer.clock())})
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer ") or not auth[7:].strip():
                    return self._send(401, {"okapi_error": "CLIENT ERROR [401]: Authorisation required"})
                api = route(method, parts.path)
                if api is None:
                    return self._send(404, {"code": "NOT_FOUND", "message": f"No mock for {method} {parts.path}"})
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    return self._send(400, {"code": "INVALID_ARGUMENT", "message": "Body is not valid JSON",
                                            "status": 400})
                path = parts.path[len(PREFIX):] if parts.path.startswith(PREFIX) else parts.path
                req = ApiRequest(api, method, path, dict(parse_qsl(parts.query)) or None, body)
                try:
                    resp = outer.backend(req)
                except LookupError as e:
                    resp = ApiResponse(501, {"code": "NOT_IMPLEMENTED", "message": str(e)})
                outer.calls.append((method, parts.path, resp.status))
                self._send(resp.status, resp.body)

            def do_GET(self): self._handle("GET")
            def do_POST(self): self._handle("POST")
            def do_DELETE(self): self._handle("DELETE")

            def log_message(self, fmt, *args):
                if not outer.quiet:
                    super().log_message(fmt, *args)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

    def start(self) -> "MockServer":
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class SimClock:
    """Simulated time: starts at ``start`` and runs at ``speed`` x real time; can be set."""

    def __init__(self, start: datetime, speed: float = 1.0):
        self.base, self.speed, self.wall = start, speed, time.monotonic()

    def __call__(self) -> datetime:
        return self.base + timedelta(seconds=(time.monotonic() - self.wall) * self.speed)

    def set(self, t: datetime) -> None:
        self.base, self.wall = t, time.monotonic()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--scenario", help="answer from this scenario's timeline instead of recorded responses")
    ap.add_argument("--speed", type=float, default=1.0, help="scenario mode: simulated seconds per real second")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    if args.scenario:
        from .simulator import scenario
        inc = scenario(args.scenario)
        clock = SimClock(inc.silence_start - timedelta(minutes=2), args.speed)
        server = MockServer(lambda req: inc.world.handle(req, clock()), args.port, clock, quiet=not args.verbose)
        what = (f"scenario '{args.scenario}' ({inc.description}) Simulated clock starts {local(clock())} Brisbane "
                f"time at {args.speed:g}x.")
    else:
        server = MockServer(FixtureTransport().send, args.port, quiet=not args.verbose)
        what = "recorded responses (real sandbox recordings in fixtures/live/ are used when present)."
    print(f"Mock Telstra sandbox on {server.base_url}, answering from {what}")
    print("Point the app at it with USE_MOCK=server. Press Ctrl+C to stop.")
    try:
        server.httpd.serve_forever()
    except KeyboardInterrupt:
        print(f"\nStopped after {len(server.calls)} calls.")


if __name__ == "__main__":
    main()
