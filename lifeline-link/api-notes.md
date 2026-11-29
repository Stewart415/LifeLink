# API notes (from the TDev sandbox, 21 Nov 2026)

## IoT Loss of Connectivity
- Subscription management only: POST/GET `/loss-of-connectivity/v0/subscriptions`, GET/DELETE `/{id}`.
- No endpoint returns current state. Events are pushed to `notificationDestination`; the sandbox can't deliver them, so events are simulated.
- No reconnect event seen: recovery is inferred from device heartbeats.
- MSISDN format `61412345678` (no plus). Wrapper key `timeStamp` (epoch ms).
- 207 partial success: item errors `AUTHORIZATION_ERROR` (403), `SUBSCRIPTION_EXISTS` (409).
- Open: real event payload shape; GET-by-id and DELETE responses not yet saved as fixtures.

## Network Availability
- `GET /network-availability/v1/status?suburb=&state=&postcode=`. Outages, not coverage.
- Buckets: `past`, `current`, `near_future`, `far_future`.
- Record: state, suburb, postcode, `start_timestamp`/`end_timestamp` ("… Australia/Sydney"), `duration` (s), `root_cause`, `description`, `is_planned`, `technology` (one per record).
- Only sandbox example locations return data (Penrith NSW 2750 works). Unknown locations return four empty lists, same as "no records".
- Suburb must be URL-encoded. Toowoomba City QLD 4350 has not worked yet.
- Wrapper key `timestamp` (lowercase). `correlation-id` is a fixed mock value.
- Open: unplanned (`current`) record not yet captured; exact `state`/`postcode` param names; near/far boundary.

## Beta Location Retrieval (CAMARA 0.5.0)
- `POST /location-retrieval/retrieve`, body `{"device":{"phoneNumber":"+61…"}}`, optional integer `maxAge` (s), `maxSurface` (m²).
- Returns CIRCLE (center, radius) or POLYGON (boundary, not closed). Fixed Melbourne CBD sample data.
- `lastLocationTime` = request time, so success never shows staleness.
- Triggers: `+61400002001` polygon, `+61400000403` 403, `+61400000404` 404, `+61400004221..4224` the 422s (mapping per code unconfirmed).
- Portal Body tab can't edit nested JSON; call the sandbox directly for other numbers.

## Beta Location Verification (closed beta)
- TRUE / FALSE / PARTIAL (`matchRate`, PARTIAL only). UNKNOWN is in the spec but no scenario returns it.
- `INVALID_AREA` = "requested area is too small" (minimum unknown). `AREA_NOT_COVERED`, `OUT_OF_RANGE` are new vs Retrieval.
- Open: endpoint path (assumed `/location-verification/verify`), request body, minimum area, whether the verdict depends on the area sent.

## Error codes
Compare on the part after the last dot. Prefixed: `LOCATION_RETRIEVAL.*` / `LOCATION_VERIFICATION.*` for UNABLE_TO_LOCATE, UNABLE_TO_FULFILL_MAX_AGE, UNABLE_TO_FULFILL_MAX_SURFACE, INVALID_AREA, AREA_NOT_COVERED. Plain: SERVICE_NOT_APPLICABLE, UNSUPPORTED_IDENTIFIER, MISSING_IDENTIFIER, IDENTIFIER_NOT_FOUND, PERMISSION_DENIED, INVALID_ARGUMENT, OUT_OF_RANGE. Note `FULFILL` (double L) in codes vs "fulfil" in scenario names.

## Opportunities to extend these APIs
From the notes above; some may be sandbox limits only.
- Loss of Connectivity: a reconnect ("connectivity restored") event. Today recovery is inferred from device heartbeats.
- Network Availability: coverage quality as well as outages. Known blackspots currently come from our own coverage layer; learned gaps could seed it.
- Location Retrieval: a true last-seen time. In the sandbox `lastLocationTime` is the request time, so a stale fix looks fresh.
