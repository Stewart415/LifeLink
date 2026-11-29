"""IoT Loss of Connectivity adapter.

What it really is: SUBSCRIPTION MANAGEMENT. You register MSISDNs with a callback URL and
Telstra pushes a notification when a device drops. There is no endpoint that returns a
device's current state, and no documented reconnect event, so recovery is inferred from the
device's own heartbeat.

Endpoints: POST/GET /subscriptions, GET/DELETE /subscriptions/{id}.
Observed: MSISDNs without "+" ("61412345678"); wrapper timestamp key "timeStamp" (epoch ms);
create items carry a per-item "status", list items don't; list has "limit" (100), no cursor seen.
The callback is never delivered in the sandbox (placeholder URL), so events are simulated.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from ..errors import parse_errors
from ..models import ConnectivityEvent, ConnState, Source, Subscription, SubscriptionBatch
from ..phone import normalise, to_loc
from ..timeutil import from_epoch_ms, parse_iso, utcnow
from .base import ApiRequest, Transport

API = "loss_of_connectivity"
PATH = "/loss-of-connectivity/v0/subscriptions"


def parse_subscription_response(status: int, body: Any, source: Source) -> SubscriptionBatch:
    body = body if isinstance(body, dict) else {}
    subs = []
    for item in body.get("subscriptions") or []:
        try:
            subs.append(Subscription(
                msisdn=normalise(item["msisdn"]),
                subscription_id=str(item["subscriptionId"]),
                callback_url=item.get("notificationDestination"),
                item_status=item.get("status"),
                source=source,
            ))
        except (KeyError, ValueError):
            continue
    errors = []
    if body.get("errors") or (status >= 300 and status != 207 and not subs):
        errors = parse_errors(API, status, body)
    ts = body.get("timeStamp") or body.get("timestamp")
    return SubscriptionBatch(subs, errors, from_epoch_ms(ts) if ts else None, source, limit=body.get("limit"))


def parse_event(payload: dict[str, Any], source: Source = Source.SIMULATED) -> ConnectivityEvent:
    """ASSUMED SHAPE. The real notification payload hasn't been seen (the sandbox can't deliver
    callbacks). Accepts a flat {"msisdn", "eventTime", "reason"} or a CAMARA/CloudEvents-style
    {"time", "type", "data": {"device": {"phoneNumber"}}}. Replace once the spec is confirmed."""
    data = payload.get("data") or {}
    msisdn = payload.get("msisdn") or (data.get("device") or {}).get("phoneNumber") or data.get("msisdn")
    when = payload.get("eventTime") or payload.get("time") or data.get("eventTime")
    reason = payload.get("reason") or payload.get("type") or data.get("reason")
    return ConnectivityEvent(normalise(msisdn), ConnState.LOST, parse_iso(when), reason, source)


class ConnectivityClient:
    def __init__(self, transport: Transport, clock: Callable[[], datetime] = utcnow):
        self.transport = transport
        self.clock = clock

    def subscribe(self, msisdns: list[str], callback_url: str) -> SubscriptionBatch:
        body = {"monitoringType": "LOSS_OF_CONNECTIVITY",
                "subscriptions": [{"msisdn": [to_loc(m) for m in msisdns],
                                   "notificationDestination": callback_url}]}
        resp = self.transport.send(ApiRequest(API, "POST", PATH, body=body))
        return parse_subscription_response(resp.status, resp.body, self.transport.source)

    def list(self) -> SubscriptionBatch:
        resp = self.transport.send(ApiRequest(API, "GET", PATH))
        return parse_subscription_response(resp.status, resp.body, self.transport.source)

    def get(self, subscription_id: str) -> SubscriptionBatch:
        resp = self.transport.send(ApiRequest(API, "GET", f"{PATH}/{subscription_id}"))
        body = resp.body
        if isinstance(body, dict) and "subscriptionId" in body:   # single object, assumed
            body = {"subscriptions": [body]}
        return parse_subscription_response(resp.status, body, self.transport.source)

    def delete(self, subscription_id: str) -> bool:
        resp = self.transport.send(ApiRequest(API, "DELETE", f"{PATH}/{subscription_id}"))
        return 200 <= resp.status < 300
